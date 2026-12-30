"""ccusage, the pricing engine: finding it, installing it, asking it.

https://github.com/ccusage/ccusage prices coding-agent usage from LiteLLM and
models.dev, with dated price changes, long-context tiers and aliases, and it
ships a release every few days. This module replaces this project's own price
catalog and matching rules with the released binary.

**Why it is not pointed at the logs.** ccusage reads the logs on disk. Agents
delete those on a rolling basis, and another machine's logs were never here,
while the database keeps both. So `price()` writes the usage that is in the
database as Claude Code transcripts in a temporary folder and has ccusage
report on that folder. One transcript is one `Bucket`, and one session row of
the report is its price. The transcript format is ccusage's main input, so it
is the most stable interface it has; Codex and opencode usage goes in the same
way because ccusage prices by model name.

**Nothing about your usage leaves the machine.** Reports run with `--offline`,
which uses the prices built into the binary, and with telemetry off. The
binary itself is downloaded once from the npm registry, pinned by version and
SHA-512 in `ccusage_release.json`. `update()` moves to the latest release, and
only runs when somebody asks for it.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import io
import json
import os
import platform
import re
import socket
import subprocess
import tarfile
import tempfile
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

REPO = "https://github.com/ccusage/ccusage"
_REGISTRY = "https://registry.npmjs.org"

#: The release this version of cc-insights was tested with.
PINNED_PATH = Path(__file__).resolve().parent / "ccusage_release.json"

#: A path to a ccusage binary to use as it is: for a platform ccusage has no
#: build for, or a machine that cannot reach the npm registry.
BINARY_ENV = "CC_INSIGHTS_CCUSAGE"

_TARGETS = ("darwin-arm64", "darwin-x64", "linux-arm64", "linux-x64",
            "win32-arm64", "win32-x64")
_ARCH = {"arm64": "arm64", "aarch64": "arm64", "x86_64": "x64", "amd64": "x64"}

_CONNECT_TIMEOUT_S = 5
_DOWNLOAD_TIMEOUT_S = 60
#: Pricing holds the database's write lock, so a hang must end.
_RUN_TIMEOUT_S = 120


class CcusageError(RuntimeError):
    """ccusage could not be installed, could not run, or gave an odd answer."""


# ------------------------------------------------------------- installing --


@dataclass(frozen=True, slots=True)
class Release:
    version: str
    #: target -> {"url", "integrity"}
    packages: Mapping[str, Mapping[str, str]]

    @classmethod
    def load(cls, path: Path) -> "Release":
        doc = json.loads(path.read_text())
        return cls(version=doc["version"], packages={
            target: {"url": p["url"], "integrity": p["integrity"]}
            for target, p in doc["packages"].items()})

    def dump(self) -> str:
        return json.dumps({"version": self.version, "packages": self.packages}, indent=2) + "\n"

    @property
    def order(self) -> tuple[int, ...]:
        return tuple(int(n) for n in re.findall(r"\d+", self.version)[:3])


def _target() -> str:
    system = {"Darwin": "darwin", "Linux": "linux", "Windows": "win32"}.get(platform.system())
    arch = _ARCH.get(platform.machine().lower())
    if system is None or arch is None:
        raise CcusageError(
            f"ccusage has no build for {platform.system()} {platform.machine()}; "
            f"set {BINARY_ENV} to a binary you built")
    return f"{system}-{arch}"


def current_release(config_dir: Path) -> Release:
    """The release in use: the pinned one, or a newer one `update()` chose."""
    pinned = Release.load(PINNED_PATH)
    try:
        chosen = Release.load(config_dir / "ccusage" / "release.json")
        newer = chosen.order > pinned.order
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return pinned       # absent, or damaged: the pinned one always works
    return chosen if newer else pinned


def _connect(address: tuple[str, int], timeout: float | None = None,
             source_address: tuple[str, int] | None = None) -> socket.socket:
    """`socket.create_connection`, but IPv4 first and quick to give up.

    The registry publishes a dozen IPv6 addresses. On a network where IPv6
    resolves but does not route, the standard version waits out the whole
    timeout on every one of them before it tries IPv4.
    """
    host, port = address
    found = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    error: OSError | None = None
    for family, kind, proto, _name, where in sorted(found, key=lambda a: a[0] != socket.AF_INET):
        sock = socket.socket(family, kind, proto)
        sock.settimeout(_CONNECT_TIMEOUT_S)
        try:
            sock.connect(where)
        except OSError as exc:
            sock.close()
            error = exc
            continue
        sock.settimeout(timeout)
        return sock
    raise error or OSError(f"no address for {host}")


class _Connection(http.client.HTTPSConnection):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._create_connection = _connect


class _Handler(urllib.request.HTTPSHandler):
    def https_open(self, req: urllib.request.Request) -> Any:
        return self.do_open(_Connection, req)


def _fetch(url: str) -> bytes:
    try:
        opener = urllib.request.build_opener(_Handler())
        with opener.open(url, timeout=_DOWNLOAD_TIMEOUT_S) as response:
            return response.read()
    except (OSError, http.client.HTTPException) as exc:
        raise CcusageError(f"could not download {url}: {exc!r}") from exc


def _install(release: Release, config_dir: Path) -> Path:
    """The binary for `release`, downloaded and verified if it is not here."""
    target = _target()
    name = "ccusage.exe" if target.startswith("win32") else "ccusage"
    binary = config_dir / "ccusage" / release.version / name
    if binary.is_file():
        return binary
    package = release.packages.get(target)
    if package is None:
        raise CcusageError(f"ccusage {release.version} has no build for {target}")
    archive = _fetch(package["url"])
    digest = "sha512-" + base64.b64encode(hashlib.sha512(archive).digest()).decode()
    if digest != package["integrity"]:
        raise CcusageError(f"{package['url']} does not match its published checksum")
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
        try:
            content = tar.extractfile(f"package/bin/{name}").read()
        except KeyError as exc:
            raise CcusageError(f"{package['url']} holds no {name}") from exc
    binary.parent.mkdir(parents=True, exist_ok=True)
    # Written beside the target and renamed, so two jobs installing at once
    # each see either no binary or a whole one.
    fd, partial = tempfile.mkstemp(dir=binary.parent)
    with os.fdopen(fd, "wb") as fh:
        fh.write(content)
    os.chmod(partial, 0o755)
    os.replace(partial, binary)
    return binary


def binary_path(config_dir: Path) -> Path:
    override = os.environ.get(BINARY_ENV)
    if override:
        return Path(override).expanduser()
    return _install(current_release(config_dir), config_dir)


def latest_release() -> Release:
    """What npm calls the latest ccusage, with the checksum of every build."""
    try:
        version = json.loads(_fetch(f"{_REGISTRY}/ccusage/latest"))["version"]
        packages = {}
        for target in _TARGETS:
            dist = json.loads(_fetch(f"{_REGISTRY}/@ccusage%2fccusage-{target}/{version}"))["dist"]
            packages[target] = {"url": dist["tarball"], "integrity": dist["integrity"]}
    except (ValueError, KeyError, TypeError) as exc:
        raise CcusageError(f"{_REGISTRY} gave an unexpected answer: {exc!r}") from exc
    return Release(version=version, packages=packages)


def update(config_dir: Path) -> tuple[Release, Release]:
    """Install the latest release. Returns (before, after).

    It has to price something before it is adopted. A release that does not
    run here, or reads usage differently, raises and the current one stays.
    """
    if os.environ.get(BINARY_ENV):
        raise CcusageError(f"{BINARY_ENV} is set, so that binary is the one in use")
    before, latest = current_release(config_dir), latest_release()
    if latest.order <= before.order:
        return before, before
    # One sample per kind of token. Each has to cost something, and a one-hour
    # cache write more than a short one: that detail changes no token count, so
    # `_match` cannot see it go missing.
    model, n = "claude-opus-4-8", 1_000
    samples = [Bucket(model, [Request(ts=1_790_000_000_000, **kind)]) for kind in (
        {"input": n}, {"output": n}, {"cache_read": n},
        {"cache_write": n, "cache_write_1h": 0}, {"cache_write": n, "cache_write_1h": n})]
    try:
        prices = _run(_install(latest, config_dir), samples, {})
    except CcusageError as exc:
        raise CcusageError(f"staying on ccusage {before.version}: {latest.version} "
                           f"does not work here: {exc}") from exc
    if not all(p.known and p.usd > 0 for p in prices) or prices[-1].usd <= prices[-2].usd:
        raise CcusageError(f"staying on ccusage {before.version}: {latest.version} "
                           f"does not price every kind of token for {model}")
    (config_dir / "ccusage" / "release.json").write_text(latest.dump())
    return before, latest


def engine(config_dir: Path) -> dict[str, str]:
    """What priced the numbers, for a footnote."""
    if os.environ.get(BINARY_ENV):
        return {"name": "ccusage", "version": "custom build", "url": REPO}
    return {"name": "ccusage", "version": current_release(config_dir).version, "url": REPO}


# ----------------------------------------------------------------- asking --


@dataclass(slots=True)
class Request:
    """One model request's tokens. `cache_write` counts every cache write;
    `cache_write_1h` is the part with the one-hour lifetime, None if unknown."""

    ts: int
    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_write: int = 0
    cache_write_1h: int | None = None

    @property
    def tokens(self) -> int:
        return self.input + self.output + self.cache_read + self.cache_write


@dataclass(slots=True)
class Bucket:
    """Requests to one model that are priced together."""

    model: str
    requests: list[Request]


@dataclass(frozen=True, slots=True)
class Price:
    usd: float
    #: False when ccusage knows no price for the model. The cost is then 0
    #: and means "unknown", not "free".
    known: bool = True
    #: ccusage used the closest paid listing of the same model.
    estimated: bool = False


def _line(bucket: str, n: int, model: str, r: Request) -> str:
    usage: dict[str, Any] = {
        "input_tokens": r.input,
        "output_tokens": r.output,
        "cache_read_input_tokens": r.cache_read,
        "cache_creation_input_tokens": r.cache_write,
    }
    if r.cache_write_1h is not None:
        usage["cache_creation"] = {
            "ephemeral_5m_input_tokens": r.cache_write - r.cache_write_1h,
            "ephemeral_1h_input_tokens": r.cache_write_1h,
        }
    when = datetime.fromtimestamp(r.ts / 1000, tz=timezone.utc)
    # ccusage drops repeated message and request ids, so every line gets its own.
    return json.dumps({
        "timestamp": when.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "requestId": f"r{bucket}-{n}",
        "message": {"id": f"m{bucket}-{n}", "model": model, "usage": usage},
    })


def price(
    buckets: Sequence[Bucket],
    *,
    config_dir: Path,
    overrides: Mapping[str, Mapping[str, float]] | None = None,
) -> list[Price]:
    """What each bucket costs, in the order given. Raises `CcusageError`.

    `overrides` is ccusage's own `pricingOverrides` shape, by model.
    """
    if not buckets:
        return []
    return _run(binary_path(config_dir), buckets, overrides or {})


def _run(
    binary: Path, buckets: Sequence[Bucket], overrides: Mapping[str, Mapping[str, float]]
) -> list[Price]:
    with tempfile.TemporaryDirectory(prefix="cci-price-") as tmp:
        root = Path(tmp)
        logs = root / "projects" / "p"
        logs.mkdir(parents=True)
        for i, bucket in enumerate(buckets):
            lines = [_line(str(i), n, bucket.model, r) for n, r in enumerate(bucket.requests)]
            (logs / f"{i}.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
        # Always passed, so ccusage never looks for the user's own config.
        config = root / "ccusage.json"
        config.write_text(json.dumps({"defaults": {"pricingOverrides": overrides}}))
        rows = _report(binary, root, config)
    try:
        return _match(buckets, rows)
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise CcusageError(f"ccusage printed an unexpected report: {exc!r}") from exc


def _report(binary: Path, root: Path, config: Path) -> list[dict[str, Any]]:
    env = {k: v for k, v in os.environ.items()
           if k.upper() in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR", "PATH")}
    env |= {
        "HOME": str(root), "USERPROFILE": str(root), "CLAUDE_CONFIG_DIR": str(root),
        "DO_NOT_TRACK": "1", "CCUSAGE_TELEMETRY_DISABLED": "1",
    }
    # Absolute, because ccusage starts in the temporary folder.
    command = [str(binary.resolve()), "claude", "session", "--json", "--offline",
               "--mode", "calculate", "--timezone", "UTC", "--config", str(config)]
    try:
        done = subprocess.run(command, cwd=root, env=env, capture_output=True,
                              encoding="utf-8", timeout=_RUN_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CcusageError(f"could not run {binary}: {exc}") from exc
    if done.returncode != 0:
        raise CcusageError(f"ccusage failed (exit {done.returncode}): "
                           f"{done.stderr.strip()[:500] or 'no message'}")
    try:
        return json.loads(done.stdout)["sessions"]
    except (ValueError, KeyError, TypeError) as exc:
        raise CcusageError(f"ccusage printed an unexpected report: {exc!r}") from exc


def _match(buckets: Sequence[Bucket], rows: Iterable[dict[str, Any]]) -> list[Price]:
    """Pair report rows with buckets, and check that every token was counted.

    The check is what makes the detour through transcripts safe: if a later
    ccusage reads them differently, this fails instead of pricing too little.
    A bucket ccusage skipped entirely, say for a model name it rejects, is
    unknown instead: one odd name must not stop everything else being priced.
    """
    by_id = {row["sessionId"]: row for row in rows}
    if buckets and not by_id:
        raise CcusageError("ccusage reported on none of the usage it was given")
    prices = []
    for i, bucket in enumerate(buckets):
        row = by_id.get(str(i))
        sent = sum(r.tokens for r in bucket.requests)
        if row is None or not row["totalTokens"]:
            prices.append(Price(usd=0.0, known=not sent))
            continue
        counted = row["totalTokens"]
        if counted != sent:
            raise CcusageError(
                f"ccusage counted {counted:,} of {sent:,} tokens for {bucket.model}")
        parts = row["modelBreakdowns"]
        prices.append(Price(
            usd=float(row["totalCost"]),
            known=not any(p.get("missingPricing") for p in parts),
            estimated=any(p.get("estimatedPricing") for p in parts),
        ))
    return prices


__all__ = [
    "BINARY_ENV", "Bucket", "CcusageError", "PINNED_PATH", "Price", "Release", "Request",
    "binary_path", "current_release", "engine", "latest_release", "price", "update",
]
