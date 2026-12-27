#!/usr/bin/env python3
"""Read-only release planning and credential-free checkout preparation for SVOD.

Only stable versions and the explicitly implemented Cargo requirement grammar
are accepted. Unknown requirements are errors, never assumed compatible.
"""
from __future__ import annotations

import argparse
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import hashlib
import io
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
import urllib.error
import urllib.request


NAME = re.compile(r"svod(?:-[a-z0-9]+)+\Z")
VERSION = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\Z")
PARTIAL = re.compile(r"(0|[1-9][0-9]*)(?:\.(0|[1-9][0-9]*|\*|x|X)(?:\.(0|[1-9][0-9]*|\*|x|X))?)?\Z")
GROUP = ("dependencies", "build-dependencies", "dev-dependencies")
USER_AGENT = "SVOD-release-planner/1.0 (https://github.com/svod-platform)"
LIMIT = 16 * 1024 * 1024
UNPACKED_LIMIT = 128 * 1024 * 1024


class ReleaseError(Exception):
    pass


def stable(value: str) -> tuple[int, int, int]:
    if not isinstance(value, str) or not VERSION.fullmatch(value):
        raise ReleaseError(f"Expected stable x.y.z version: {value!r}")
    return tuple(map(int, value.split(".")))


def requirement(req: str):
    """Cargo stable subset: caret, tilde, wildcard, exact and comparison ranges.
    Pre-release and incomplete comparison specifiers are rejected on purpose.
    """
    if not isinstance(req, str) or not req.strip():
        raise ReleaseError(f"Invalid requirement: {req!r}")
    checks = []
    for clause in req.split(","):
        clause = clause.strip()
        m = re.fullmatch(r"(\^|~|>=|<=|>|<|=)?\s*(.+)", clause)
        if not m:
            raise ReleaseError(f"Unsupported Cargo requirement: {req!r}")
        op, body = m.groups()
        if body in ("*", "x", "X") and op is None:
            continue
        p = PARTIAL.fullmatch(body)
        if not p:
            raise ReleaseError(f"Unsupported Cargo requirement (stable only): {req!r}")
        parts = [x for x in p.groups() if x is not None]
        wild = any(x in ("*", "x", "X") for x in parts)
        if wild:
            if op or any(x.isdigit() for x in parts[next(i for i, x in enumerate(parts) if not x.isdigit()):]):
                raise ReleaseError(f"Invalid wildcard: {req!r}")
            prefix = tuple(int(x) for x in parts if x.isdigit())
            checks.append(lambda v, prefix=prefix: v[:len(prefix)] == prefix)
            continue
        values = tuple(map(int, parts))
        lo = values + (0,) * (3 - len(values))
        a, b, c = lo
        if op in (">=", "<=", ">", "<", "="):
            if len(values) != 3:
                raise ReleaseError(f"Use full versions in comparisons: {req!r}")
            pred = {
                ">=": lambda v, lo: v >= lo, "<=": lambda v, lo: v <= lo,
                ">": lambda v, lo: v > lo, "<": lambda v, lo: v < lo,
                "=": lambda v, lo: v == lo,
            }[op]
            checks.append(lambda v, pred=pred, lo=lo: pred(v, lo))
            continue
        if op == "~":
            hi = (a + 1, 0, 0) if len(values) == 1 else (a, b + 1, 0)
        elif a or len(values) == 1:
            hi = (a + 1, 0, 0)
        elif b or len(values) == 2:
            hi = (a, b + 1, 0)
        else:
            hi = (a, b, c + 1)
        checks.append(lambda v, lo=lo, hi=hi: lo <= v < hi)
    return lambda v: all(check(stable(v)) for check in checks)


def read_url(url: str, *, missing_ok=False) -> bytes | None:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read(LIMIT + 1)
            if len(body) > LIMIT:
                raise ReleaseError(f"Oversize response: {url}")
            return body
    except urllib.error.HTTPError as e:
        if e.code == 404 and missing_ok:
            return None
        raise ReleaseError(f"Registry request failed ({e.code}): {url}") from e
    except OSError as e:
        raise ReleaseError(f"Registry request failed: {url}: {e}") from e


def index_path(name: str) -> str:
    if not NAME.fullmatch(name):
        raise ReleaseError(f"Not an allowed SVOD crate name: {name}")
    return f"{name[:2]}/{name[2:4]}/{name}"


def registry_index(name: str) -> list[dict]:
    raw = read_url("https://index.crates.io/" + index_path(name), missing_ok=True)
    records = [] if raw is None else [json.loads(line) for line in raw.splitlines() if line.strip()]
    if any(row.get("name") != name or "vers" not in row or "yanked" not in row for row in records):
        raise ReleaseError(f"Invalid registry index: {name}")
    return records


def matching(records: list[dict], req: str) -> list[dict]:
    accepts = requirement(req)
    return sorted(
        (row for row in records if not row["yanked"] and row.get("availability", "available") == "available" and VERSION.fullmatch(row["vers"]) and accepts(row["vers"])),
        key=lambda row: stable(row["vers"]), reverse=True,
    )


@dataclass(frozen=True)
class Dep:
    crate: str
    alias: str
    req: str | None
    path: str | None
    kind: str
    optional: bool

    @property
    def registry(self) -> bool:
        # Cargo omits dev dependencies on publication if they have no version.
        return self.kind != "dev-dependencies" or self.req is not None


@dataclass
class Crate:
    name: str
    version: str
    manifest: Path
    publish: bool
    deps: list[Dep]

    @property
    def tag(self) -> str:
        # The relational crate lives in the graphql repository, and releases independently.
        return ("relational-v" if self.name == "svod-relational" else "v") + self.version


def manifest(path: Path) -> Crate:
    path = path.resolve()
    data = tomllib.loads(path.read_text())
    pkg = data["package"]
    name, version = pkg["name"], pkg["version"]
    index_path(name)
    stable(version)
    allowed = pkg.get("publish", True)
    publish = allowed is True or (isinstance(allowed, list) and "crates-io" in allowed)
    all_tables = [data] + list(data.get("target", {}).values())
    deps: list[Dep] = []
    for table in all_tables:
        for kind in GROUP:
            for alias, spec in table.get(kind, {}).items():
                cfg = {"version": spec} if isinstance(spec, str) else spec
                if cfg.get("workspace"):
                    raise ReleaseError(f"Resolve inherited workspace dependency in {path}: {alias}")
                crate = cfg.get("package", alias)
                path_dep, req = cfg.get("path"), cfg.get("version")
                if not NAME.fullmatch(crate):
                    if (path_dep or cfg.get("git")) and not (kind == "dev-dependencies" and not req):
                        raise ReleaseError(f"Unmanaged path/git dependency in {name}: {crate}")
                    continue
                if cfg.get("registry") not in (None, "crates-io"):
                    raise ReleaseError(f"Unsupported registry for {name}: {crate}")
                if cfg.get("git"):
                    raise ReleaseError(f"Unexpected git dependency for {name}: {crate}")
                if path_dep is not None and not isinstance(path_dep, str):
                    raise ReleaseError(f"Unsupported path dependency: {name}/{crate}")
                if req is not None:
                    requirement(req)
                deps.append(Dep(crate, alias, req, path_dep, kind, bool(cfg.get("optional"))))
    return Crate(name, version, path, publish, deps)


def inventory(root: Path, extra: list[Path]) -> dict[str, Crate]:
    paths = sorted(root.glob("svod-*/Cargo.toml"))
    relational = root / "svod-plugin-graphql/relational/Cargo.toml"
    if relational.is_file():
        paths.append(relational)
    paths += [p / "Cargo.toml" if p.is_dir() else p for p in extra]
    result = {}
    for path in paths:
        crate = manifest(path)
        if crate.name in result:
            raise ReleaseError(f"Duplicate crate in inventory: {crate.name}")
        result[crate.name] = crate
    return result


def make_plan(crates: dict[str, Crate], indexes: dict[str, list[dict]], requested: set[str]) -> dict:
    if requested.difference(crates):
        raise ReleaseError(f"Unknown requested crates: {sorted(requested.difference(crates))}")
    reverse = defaultdict(set)
    local_mismatches = []
    for crate in crates.values():
        for dep in crate.deps:
            if not dep.registry:
                continue
            reverse[dep.crate].add(crate.name)
            if dep.crate in crates and dep.req and not requirement(dep.req)(crates[dep.crate].version):
                local_mismatches.append({"consumer": crate.name, "dependency": dep.crate,
                    "requirement": dep.req, "local_version": crates[dep.crate].version})
    impacted = set(requested)
    pending = deque(requested)
    while pending:
        for consumer in reverse[pending.popleft()]:
            if consumer not in impacted:
                pending.append(consumer)
                impacted.add(consumer)
    # Bootstrap prerequisites only if an already-published compatible version is unavailable.
    selected = set(requested)
    before = defaultdict(set)
    blockers = defaultdict(list)
    statuses = {}
    for crate in crates.values():
        rows = indexes[crate.name]
        exact = [r for r in rows if r["vers"] == crate.version]
        if not crate.publish:
            state = "publish-disabled"
        elif exact:
            state = "version-already-published-yanked" if exact[0]["yanked"] else "version-already-published"
        elif rows:
            state = "new-version"
        else:
            state = "bootstrap-required"
        statuses[crate.name] = {"version": crate.version, "tag": crate.tag, "state": state}
    todo = deque(sorted(selected))
    while todo:
        name = todo.popleft()
        crate = crates[name]
        if not crate.publish:
            blockers[name].append("package.publish forbids crates.io; explicit manifest change required")
        if any(r["vers"] == crate.version for r in indexes[name]):
            blockers[name].append(f"version {crate.version} already exists in registry; never overwrite or unyank")
        for dep in crate.deps:
            if not dep.registry:
                continue
            if dep.req is None:
                blockers[name].append(f"{dep.crate} {dep.kind}: missing registry version")
                continue
            candidates = matching(indexes[dep.crate], dep.req)
            if candidates:
                continue
            if dep.crate not in crates or not requirement(dep.req)(crates[dep.crate].version):
                blockers[name].append(f"{dep.crate}: no published or local candidate matching {dep.req}")
                continue
            before[name].add(dep.crate)
            if dep.crate not in selected:
                selected.add(dep.crate)
                todo.append(dep.crate)
    # Dependency-first layers; exclude blocked crates and all blocked descendants.
    layers = []
    unresolved = selected.copy()
    while unresolved:
        ready = sorted(n for n in unresolved if not blockers[n] and not (before[n] & unresolved))
        if not ready:
            break
        layers.append(ready)
        unresolved.difference_update(ready)
    for name in sorted(unresolved):
        waits = sorted(before[name] & unresolved)
        if waits:
            blockers[name].append("pending prerequisites (blocked or cycle): " + ", ".join(waits))
    return {
        "requested": sorted(requested),
        "review_and_test_downstream": sorted(impacted - requested),
        "local_requirement_mismatches": sorted(local_mismatches, key=lambda x: (x["consumer"], x["dependency"])),
        "additional_prerequisites": sorted(selected - requested),
        "possible_release_layers": layers,
        "blocked": {n: sorted(set(blockers[n])) for n in sorted(unresolved)},
        "crates": statuses,
    }


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


def guard(repo: Path, crate: Crate, expected: str, event: str, ref: str) -> None:
    if not crate.publish:
        raise ReleaseError(f"package.publish forbids crates.io for {crate.name}")
    if expected != crate.version:
        raise ReleaseError(f"Expected version {expected!r}; manifest is {crate.version}")
    # Release workflow never works from uncommitted sources.
    if git(repo, "status", "--porcelain"):
        raise ReleaseError("Working directory is not clean")
    if event == "push":
        if ref != "refs/tags/" + crate.tag:
            raise ReleaseError(f"Release tag must be {crate.tag}")
        if git(repo, "rev-parse", crate.tag + "^{commit}") != git(repo, "rev-parse", "HEAD"):
            raise ReleaseError("Tag does not point to checked-out commit")
        try:
            subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", "HEAD", "refs/remotes/origin/main"], check=True)
        except subprocess.CalledProcessError as e:
            raise ReleaseError("Release tag must point to a reviewed commit in main") from e
    elif event != "workflow_dispatch":
        raise ReleaseError(f"Unsupported release event: {event}")


def clean_rel_path(value: str, root: Path, manifest_file: Path, name: str) -> Path:
    raw = PurePosixPath(value)
    if raw.is_absolute() or "\\" in value:
        raise ReleaseError(f"Unsafe dependency path {value!r}")
    target = (manifest_file.parent / value).resolve()
    # Only the one known nested package can be local to the same repository.
    if name == "svod-relational" and target == root / "relational":
        return target
    if target != root.parent / name:
        raise ReleaseError(f"Unexpected sibling dependency {name}: {value!r}")
    return target


def unpack_verified(raw: bytes, dest: Path, name: str, version: str, checksum: str) -> None:
    if hashlib.sha256(raw).hexdigest() != checksum:
        raise ReleaseError(f"SHA256 mismatch downloading {name} {version}")
    if dest.exists():
        raise ReleaseError(f"Refusing to overwrite existing sibling: {dest}")
    prefix = f"{name}-{version}"
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        target = Path(tmp)
        total = 0
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as archive:
            for member in archive:
                parts = PurePosixPath(member.name).parts
                if not parts or parts[0] != prefix or ".." in parts or not (member.isfile() or member.isdir()):
                    raise ReleaseError(f"Unsafe archive entry in {name}: {member.name!r}")
                total += member.size
                if total > UNPACKED_LIMIT:
                    raise ReleaseError(f"Oversize unpacked archive: {name}")
                archive.extract(member, target, filter="data")
        extracted = target / prefix
        actual = manifest(extracted / "Cargo.toml")
        if (actual.name, actual.version) != (name, version):
            raise ReleaseError(f"Package identity mismatch: {name} {version}")
        shutil.move(extracted, dest)


def prepare(repo: Path, crate: Crate, indexes: dict[str, list[dict]], event: str) -> None:
    owner = indexes[crate.name]
    if any(row["vers"] == crate.version for row in owner):
        raise ReleaseError(f"Version {crate.version} already exists; verify published crate before retry")
    if event == "push" and not owner:
        raise ReleaseError(f"First publish of {crate.name} requires authorized manual bootstrap; OIDC cannot create a crate")
    selection = defaultdict(list)
    for dep in crate.deps:
        if not dep.registry:
            # Release jobs do not assume unavailable unpublished dev fixtures. Existing
            # SVOD manifests have versioned path deps; future versionless path fixtures
            # must be bundled within the same repository (otherwise fail clearly).
            if dep.path:
                dest = (crate.manifest.parent / dep.path).resolve()
                if not dest.is_relative_to(repo) or not (dest / "Cargo.toml").is_file():
                    raise ReleaseError(f"Versionless out-of-repository test dependency needs explicit fixture strategy: {dep.crate}")
            continue
        if dep.req is None:
            raise ReleaseError(f"Missing registry requirement: {dep.crate}")
        if not matching(indexes[dep.crate], dep.req):
            raise ReleaseError(f"No non-yanked registry version of {dep.crate} matching {dep.req}; release its dependency first")
        if dep.path:
            dest = clean_rel_path(dep.path, repo, crate.manifest, dep.crate)
            selection[(dep.crate, dest)].append(dep.req)
    for (name, dest), reqs in sorted(selection.items()):
        candidates = [r for r in matching(indexes[name], reqs[0]) if all(requirement(req)(r["vers"]) for req in reqs)]
        if not candidates:
            raise ReleaseError(f"No common compatible published version for path {name}: {reqs}")
        if dest.is_relative_to(repo):
            nested = manifest(dest / "Cargo.toml")
            if nested.name != name or not all(requirement(req)(nested.version) for req in reqs):
                raise ReleaseError(f"Nested crate manifest does not satisfy dependency {name}: {reqs}")
            if not any(r["vers"] == nested.version for r in candidates):
                raise ReleaseError(f"Publish the exact nested crate {name} {nested.version} before its consumer")
            continue
        candidate = candidates[0]
        version = candidate["vers"]
        print(f"Preparing compatible registry sibling {name} {version}", flush=True)
        data = read_url(f"https://static.crates.io/crates/{name}/{name}-{version}.crate")
        unpack_verified(data, dest, name, version, candidate["cksum"])


def load_indexes(names: set[str]) -> dict[str, list[dict]]:
    with ThreadPoolExecutor(max_workers=4) as pool:
        return dict(zip(sorted(names), pool.map(registry_index, sorted(names))))


def archive_checkout(repo: Path, stage: Path) -> None:
    """Copy only tracked files from the verified commit into an empty staging directory.

    There is no .git metadata or working-directory content in the stage. Cargo
    may regenerate its development lockfile, not the original checkout's lock.
    """
    if stage.exists() or stage.is_relative_to(repo):
        raise ReleaseError("Stage must be an absent directory outside the source checkout")
    stage.parent.mkdir(parents=True, exist_ok=True)
    stage.mkdir()
    raw = subprocess.check_output(["git", "-C", str(repo), "archive", "--format=tar", "HEAD"])
    if len(raw) > UNPACKED_LIMIT:
        raise ReleaseError("Source archive exceeds stage size limit")
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as archive:
        for member in archive:
            parts = PurePosixPath(member.name).parts
            if (not parts or ".." in parts or parts[0] == "/" or ".git" in parts
                    or not (member.isfile() or member.isdir())):
                raise ReleaseError(f"Unsafe tracked archive entry: {member.name!r}")
            if ".cargo" in parts and parts[-1] in ("config", "config.toml"):
                raise ReleaseError("Repository Cargo configuration requires explicit release review")
            archive.extract(member, stage, filter="data")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    plan = sub.add_parser("plan", help="Inspect registry and plan only the selected crates")
    plan.add_argument("--root", type=Path, required=True)
    plan.add_argument("--extra", action="append", type=Path, default=[])
    plan.add_argument("--changed", nargs="+", required=True, help="Explicit requested crate names or all")
    prep = sub.add_parser("prepare", help="Guard tag and hydrate path deps from verified published crates")
    prep.add_argument("--repo", type=Path, default=Path("."))
    prep.add_argument("--manifest", type=Path, default=Path("Cargo.toml"))
    prep.add_argument("--expected", required=True)
    prep.add_argument("--event", required=True, choices=["push", "workflow_dispatch"])
    prep.add_argument("--ref", required=True)
    prep.add_argument("--stage", type=Path, required=True, help="Absent directory outside source checkout; only tracked files are copied")
    published = sub.add_parser("verify-published", help="Verify expected crate checksum in public index")
    published.add_argument("name")
    published.add_argument("version")
    published.add_argument("checksum")
    args = parser.parse_args()
    if args.command == "verify-published":
        stable(args.version)
        if not re.fullmatch(r"[a-f0-9]{64}", args.checksum):
            raise ReleaseError("Invalid expected checksum")
        for attempt in range(24):
            rows = [r for r in registry_index(args.name) if r["vers"] == args.version]
            if rows:
                if rows[0]["cksum"] != args.checksum or rows[0]["yanked"] or rows[0].get("availability", "available") != "available":
                    raise ReleaseError("Published registry checksum or state differs from verified package")
                print(f"Verified published {args.name} {args.version} with expected checksum")
                return
            time.sleep(5)
        raise ReleaseError("Version not visible in index after 120 seconds; check registry before retry")
    if args.command == "plan":
        crates = inventory(args.root, args.extra)
        indexes = load_indexes(set(crates) | {dep.crate for c in crates.values() for dep in c.deps if dep.registry})
        requested = set(crates) if args.changed == ["all"] else set(args.changed)
        print(json.dumps(make_plan(crates, indexes, requested), indent=2))
    else:
        repo = args.repo.resolve()
        selected = (repo / args.manifest).resolve()
        if not selected.is_relative_to(repo):
            raise ReleaseError("Manifest path must be inside repository")
        crate = manifest(selected)
        guard(repo, crate, args.expected, args.event, args.ref)
        indexes = load_indexes({crate.name} | {d.crate for d in crate.deps if d.registry})
        stage = args.stage.resolve()
        archive_checkout(repo, stage)
        staged_crate = manifest(stage / selected.relative_to(repo))
        if (staged_crate.name, staged_crate.version, staged_crate.deps, staged_crate.publish) != (crate.name, crate.version, crate.deps, crate.publish):
            raise ReleaseError("Manifest in git archive differs from verified manifest")
        prepare(stage, staged_crate, indexes, args.event)
        print(f"Prepared stage from commit {git(repo, 'rev-parse', 'HEAD')}: {crate.name} {crate.version}")


if __name__ == "__main__":
    try:
        main()
    except (ReleaseError, OSError, subprocess.CalledProcessError, ValueError, KeyError) as error:
        print(f"Release check failed: {error}", file=sys.stderr)
        sys.exit(1)
