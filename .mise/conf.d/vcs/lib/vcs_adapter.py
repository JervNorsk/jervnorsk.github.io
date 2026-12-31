"""Project one explicitly selected Git provider onto native VCS2L."""
import argparse
import ipaddress
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
from urllib.parse import parse_qsl, urlsplit, urlunsplit

import yaml


class ContractError(Exception):
    pass


class UniqueLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        result = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str) or key in result:
                raise ContractError("Duplicate or invalid YAML mapping key")
            result[key] = self.construct_object(value_node, deep=deep)
        return result


SHA = re.compile(r"[0-9a-f]{40}")
NAME = re.compile(r"[a-z][a-z0-9-]*")
LEAF = re.compile(r"[a-z0-9][a-z0-9._-]*")


SCP_URL = re.compile(r"(?P<user>[A-Za-z0-9][A-Za-z0-9._-]*)@(?P<host>\[[^\]]+\]|[A-Za-z0-9._-]+):(?P<path>[A-Za-z0-9._/-]+)")
HOST_ALIAS = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,253}")
SENSITIVE_QUERY = re.compile(r"token|password|secret|credential|auth|signature|key", re.IGNORECASE)


def host_literal(value):
    """A host only, not a URL, user, port, path or SSH option."""
    if not isinstance(value, str) or not value:
        raise ContractError("Expected a hostname or SSH Host alias")
    if HOST_ALIAS.fullmatch(value) and ".." not in value:
        return value
    candidate = value[1:-1] if value.startswith("[") and value.endswith("]") else value
    try:
        if "%" not in candidate:
            return "[" + str(ipaddress.IPv6Address(candidate)) + "]"
    except ValueError:
        pass
    raise ContractError("Invalid host override: use a host or SSH alias, not a user, port or path")


def authority_parts(url):
    user, sep, hostport = url.netloc.rpartition("@")
    if not sep:
        hostport = url.netloc
    match = re.fullmatch(r"(\[[^\]]+\]|[A-Za-z0-9._-]+)(:[0-9]+)?", hostport)
    if not match or (sep and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", user)):
        raise ContractError("Invalid URL authority")
    host_literal(match.group(1))
    if url.port is not None and not 1 <= url.port <= 65535:
        raise ContractError("Invalid URL port")
    return (user + "@" if sep else ""), match.group(2) or ""


def valid_url(value):
    """Allow explicit native Git transports, never embedded credentials."""
    if (not isinstance(value, str) or not value or
            any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value) or "\\" in value):
        return False
    scp = SCP_URL.fullmatch(value)
    try:
        if scp:
            host_literal(scp["host"])
            return True
        if PurePosixPath(value).is_absolute():
            return True
        url = urlsplit(value)
        if url.fragment or url.password or not url.path:
            return False
        if url.scheme == "file":
            return not url.netloc and not url.query and PurePosixPath(url.path).is_absolute()
        if url.scheme not in ("https", "ssh") or not url.hostname:
            return False
        authority_parts(url)
        if url.scheme == "https":
            if url.username is not None:
                return False
            if url.query and any(SENSITIVE_QUERY.search(key) for key, _ in
                                 parse_qsl(url.query, keep_blank_values=True, strict_parsing=True)):
                return False
            return True
        return not url.query and (url.username is None or bool(re.fullmatch(r"[A-Za-z0-9._-]+", url.username)))
    except (ValueError, ContractError):
        return False


def effective_url(value, host):
    """Project one selected URL with a host override; preserve all other fields."""
    if not valid_url(value):
        raise ContractError("Invalid provider URL")
    if host is None:
        return value
    replacement = host_literal(host)
    scp = SCP_URL.fullmatch(value)
    if scp:
        return f'{scp["user"]}@{replacement}:{scp["path"]}'
    url = urlsplit(value)
    if url.scheme not in ("ssh", "https"):
        raise ContractError("Host override is unavailable for local file/path providers")
    # Keep the original explicit port text (including absent port). URL
    # validation has already rejected credential-bearing userinfo.
    user, suffix = authority_parts(url)
    netloc = user + replacement + suffix
    result = urlunsplit((url.scheme, netloc, url.path, url.query, url.fragment))
    if not valid_url(result):
        raise ContractError("Invalid effective provider URL")
    return result



def is_sha(value):
    return isinstance(value, str) and bool(SHA.fullmatch(value))


SEMVER = re.compile(r"v?(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?")


def is_semver(value):
    match = SEMVER.fullmatch(value)
    return bool(match and not any(part.isdecimal() and len(part) > 1 and part.startswith("0")
                                  for part in (match.group(4) or "").split(".")))


def version_parts(value):
    """Plain SemVer release tag, named branch, or explicit disambiguating ref."""
    if not isinstance(value, str) or not value:
        raise ContractError("Expected Git branch or release tag")
    if re.fullmatch(r"[a-fA-F0-9]{40}", value):
        raise ContractError("Raw SHA versions are not supported; declare a branch or release tag")
    if value.startswith("refs/tags/") or is_semver(value):
        name = value.removeprefix("refs/tags/")
        if not name or name.startswith("-") or subprocess.run(
            ["git", "check-ref-format", "refs/tags/" + name], capture_output=True
        ).returncode:
            raise ContractError("Invalid Git tag ref")
        return "tag", name
    name = value.removeprefix("refs/heads/")
    if not name or name.startswith(("-", "@{-", "refs/")):
        raise ContractError("Invalid Git branch")
    checked = subprocess.run(["git", "check-ref-format", "--branch", name],
                             capture_output=True, text=True)
    if checked.returncode or checked.stdout.strip() != name:
        raise ContractError("Invalid Git branch")
    return "branch", name



def load_manifest(root, provider, host=None):
    if not NAME.fullmatch(provider):
        raise ContractError("Invalid provider name")
    if host is not None:
        host_literal(host)
    data = yaml.load((root / "repo.yaml").read_text(), Loader=UniqueLoader)
    if not isinstance(data, dict) or set(data) != {"repositories"}:
        raise ContractError("Expected repositories mapping")
    records = data["repositories"]
    if not isinstance(records, dict) or not records:
        raise ContractError("Empty or invalid repositories mapping")
    projection = {}
    seen = set()
    for path, spec in records.items():
        parts = PurePosixPath(path).parts
        category_path = (len(parts) == 2 and parts[0] in ("infra", "lib", "platform")
                         and LEAF.fullmatch(parts[1]) and path == "/".join(parts))
        if path != ".playbook" and not category_path:
            raise ContractError(f"Unsafe checkout path: {path}")
        dest = root / path
        if dest.is_symlink() or dest.parent.is_symlink() or not dest.resolve().is_relative_to(root):
            raise ContractError(f"Linked or escaping checkout: {path}")
        if dest.resolve() in seen:
            raise ContractError(f"Checkout path collision: {path}")
        seen.add(dest.resolve())
        if not isinstance(spec, dict) or set(spec) != {"type", "version", "providers"}:
            raise ContractError(f"Invalid record: {path}")
        if spec["type"] != "git":
            raise ContractError(f"Expected Git repository: {path}")
        try:
            version_parts(spec["version"])
        except ContractError as error:
            raise ContractError(f"{path}: {error}") from None
        providers = spec["providers"]
        if not isinstance(providers, dict) or not providers:
            raise ContractError(f"Expected provider map: {path}")
        if any(not NAME.fullmatch(name) or not valid_url(url) for name, url in providers.items()):
            raise ContractError(f"Invalid provider URL or name: {path}")
        if provider not in providers:
            raise ContractError(f"Provider {provider} missing for {path}")
        try:
            url = effective_url(providers[provider], host)
        except ContractError as error:
            raise ContractError(f"Provider {provider}, checkout {path}: {error}") from None
        projection[path] = {"type": "git", "url": url, "version": spec["version"]}
    return data, {"repositories": projection}


def git(path, *args):
    return subprocess.check_output(["git", "-C", str(path), *args], text=True,
                                   stderr=subprocess.DEVNULL).strip()


def inspect_checkout(root, path, spec, provider, *, require_clean=False):
    dest = root / path
    if not (dest / ".git").is_dir():
        raise ContractError(f"Provider {provider}: missing or non-repository checkout {path}")
    try:
        if Path(git(dest, "rev-parse", "--show-toplevel")).resolve() != dest:
            raise ContractError(f"Unexpected Git root: {path}")
        if git(dest, "config", "--local", "--get", "remote.origin.url") != spec["url"]:
            raise ContractError(f"Provider {provider}: existing checkout {path} uses another origin; use the original provider/host or a fresh workspace")
        if require_clean and git(dest, "status", "--porcelain"):
            raise ContractError(f"Refusing dirty checkout: {path}")
    except subprocess.CalledProcessError:
        raise ContractError(f"Provider {provider}: unable to inspect checkout {path}") from None


def tracking_ref(branch):
    return f"refs/remotes/origin/{branch}"


def tag_ref(name):
    return f"refs/tags/{name}"


def remote_version(path, spec, provider):
    kind, name = version_parts(spec["version"])
    branch = f"refs/heads/{name}"
    tag = tag_ref(name)
    refs = [branch, tag, tag + "^{}"]
    result = subprocess.run(["git", "ls-remote", "--exit-code", spec["url"], *refs],
                            capture_output=True, text=True)
    if result.returncode:
        raise ContractError(f"Provider {provider}: missing or inaccessible {kind} {name} for {path}")
    values = {}
    for line in result.stdout.splitlines():
        head, sep, actual = line.partition("\t")
        if not sep or actual not in refs or actual in values or not is_sha(head):
            raise ContractError(f"Provider {provider}: unexpected reference response for {path}")
        values[actual] = head
    ambiguous = branch in values and tag in values
    if ambiguous and not spec["version"].startswith(("refs/heads/", "refs/tags/")):
        raise ContractError(f"Ambiguous branch/tag {name} for {path}; use refs/heads/{name} or refs/tags/{name}")
    if kind == "branch":
        if branch not in values:
            raise ContractError(f"Provider {provider}: missing branch {name} for {path}")
        return {"kind": kind, "name": name, "commit": values[branch], "ambiguous": ambiguous}
    if tag not in values:
        raise ContractError(f"Provider {provider}: missing tag {name} for {path}")
    return {"kind": kind, "name": name, "object": values[tag], "commit": values.get(tag + "^{}", values[tag]), "ambiguous": ambiguous}



def inspect_branch(dest, path, branch):
    if git(dest, "branch", "--show-current") != branch:
        raise ContractError(f"Refusing unrelated or detached branch: {path}; expected {branch}")
    try:
        upstream = git(dest, "rev-parse", "--symbolic-full-name", "@{upstream}")
    except subprocess.CalledProcessError:
        raise ContractError(f"Missing upstream tracking: {path}; expected origin/{branch}") from None
    if upstream != tracking_ref(branch):
        raise ContractError(f"Unexpected upstream tracking: {path}; expected origin/{branch}")


def ancestor(dest, left, right):
    result = subprocess.run(["git", "-C", str(dest), "merge-base", "--is-ancestor", left, right],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if result.returncode not in (0, 1):
        raise ContractError("Cannot establish Git ancestry")
    return result.returncode == 0


def fetch_update_plan(root, path, branch, provider):
    dest = root / path
    before = git(dest, "rev-parse", "HEAD")
    result = subprocess.run(["git", "-C", str(dest), "fetch", "--no-tags", "origin",
                            f"refs/heads/{branch}:{tracking_ref(branch)}"])
    if result.returncode:
        raise ContractError(f"Provider {provider}: cannot fetch branch {branch} for {path}; remote history may have changed")
    target = git(dest, "rev-parse", tracking_ref(branch))
    if not ancestor(dest, before, target):
        if ancestor(dest, target, before):
            raise ContractError(f"Refusing local branch ahead of origin: {path}")
        raise ContractError(f"Refusing divergent branch: {path}")
    return before, target


def inspect_tag(dest, path, resolved, provider, *, fresh=False):
    ref = tag_ref(resolved["name"])
    local = subprocess.run(["git", "-C", str(dest), "rev-parse", "--verify", "--quiet", ref],
                           capture_output=True, text=True)
    if local.returncode and fresh:
        # A fresh SHA clone may not have received this tag. Fetch its exact
        # named ref without force, then verify the object and peeled commit.
        result = subprocess.run(["git", "-C", str(dest), "fetch", "--no-tags", "origin", f"{ref}:{ref}"])
        if result.returncode:
            raise ContractError(f"Provider {provider}: cannot fetch release tag {resolved['name']} for {path}")
        local = subprocess.run(["git", "-C", str(dest), "rev-parse", "--verify", "--quiet", ref],
                               capture_output=True, text=True)
    if local.returncode or local.stdout.strip() != resolved["object"]:
        raise ContractError(f"Provider {provider}: release tag drift or missing local tag {resolved['name']} for {path}; no tag moved")
    try:
        peeled = git(dest, "rev-parse", "--verify", ref + "^{commit}")
    except subprocess.CalledProcessError:
        raise ContractError(f"Release tag does not point to a commit: {path}") from None
    if peeled != resolved["commit"] or git(dest, "rev-parse", "HEAD") != resolved["commit"]:
        raise ContractError(f"Provider {provider}: release tag checkout changed for {path}")
    if git(dest, "branch", "--show-current"):
        raise ContractError(f"Expected detached release tag checkout: {path}")


def attach_ambiguous_branch(dest, path, resolved):
    """Native vcs refuses an ambiguous branch/tag name; attach verified fresh clone only."""
    branch = resolved["name"]
    if git(dest, "branch", "--show-current"):
        return
    if (git(dest, "rev-parse", "HEAD") != resolved["commit"] or
            git(dest, "rev-parse", tracking_ref(branch)) != resolved["commit"]):
        raise ContractError(f"Ambiguous branch changed during fresh import: {path}")
    local = subprocess.run(["git", "-C", str(dest), "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"],
                           capture_output=True, text=True)
    if local.returncode:
        subprocess.run(["git", "-C", str(dest), "switch", "--track", "-c", branch, f"origin/{branch}"], check=True)
    else:
        if local.stdout.strip() != resolved["commit"]:
            raise ContractError(f"Unexpected fresh local branch: {path}")
        subprocess.run(["git", "-C", str(dest), "switch", branch], check=True)
        subprocess.run(["git", "-C", str(dest), "branch", "--set-upstream-to", f"origin/{branch}", branch], check=True)


def check_new(root, path, spec, provider, resolved):
    inspect_checkout(root, path, spec, provider, require_clean=True)
    dest = root / path
    if resolved["kind"] == "tag":
        inspect_tag(dest, path, resolved, provider, fresh=True)
    else:
        branch = resolved["name"]
        if resolved["ambiguous"]:
            attach_ambiguous_branch(dest, path, resolved)
        inspect_branch(dest, path, branch)
        if git(dest, "rev-parse", "HEAD") != git(dest, "rev-parse", tracking_ref(branch)):
            raise ContractError(f"New branch does not match fetched upstream: {path}")


def startup(root, projection, provider):
    records = projection["repositories"]
    missing, existing_branches, existing_tags = {}, {}, {}
    # Validate all existing working copies before any fetch or import.
    for path, spec in records.items():
        dest = root / path
        kind, name = version_parts(spec["version"])
        if not dest.exists():
            missing[path] = spec
            continue
        inspect_checkout(root, path, spec, provider, require_clean=True)
        if kind == "branch":
            inspect_branch(dest, path, name)
            existing_branches[path] = name
        elif kind == "tag":
            if git(dest, "branch", "--show-current"):
                raise ContractError(f"Expected detached release tag checkout: {path}")
            existing_tags[path] = spec
    # Named refs must exist on the selected provider before mutation.
    resolved = {path: remote_version(path, spec, provider) for path, spec in records.items()}
    for path in existing_tags:
        inspect_tag(root / path, path, resolved[path], provider)
    # Fetch only the declared tracking ref; no working-tree change yet.
    plans = {path: fetch_update_plan(root, path, branch, provider)
             for path, branch in existing_branches.items()}
    if missing:
        # VCS2L uses plain branch names; release tags are projected to their
        # verified peeled commit to guarantee detached, exact checkout.
        native = {"repositories": {
            path: {**spec, "version": (resolved[path]["name"] if resolved[path]["kind"] == "branch"
                                       and not resolved[path]["ambiguous"] else resolved[path]["commit"])}
            for path, spec in missing.items()
        }}
        result = subprocess.run(["vcs", "import", "--workers", "1", "--retry", "0", "--skip-existing", "."],
                                input=yaml.safe_dump(native, sort_keys=False), text=True)
        failed = []
        for path, spec in missing.items():
            try:
                check_new(root, path, spec, provider, resolved[path])
            except (ContractError, subprocess.CalledProcessError) as error:
                failed.append(f"{path} expected {spec['version']}: {error}")
        if result.returncode or failed:
            detail = "\n".join(failed) or "See native importer diagnostics"
            raise ContractError(f"Provider {provider}: native import failed; partial checkouts may remain\n{detail}")
    # Recheck the local state before each fast-forward; never switch branch,
    # force/reset, merge divergent history or create a commit.
    for path, (before, target) in plans.items():
        spec = records[path]
        dest = root / path
        inspect_checkout(root, path, spec, provider, require_clean=True)
        inspect_branch(dest, path, existing_branches[path])
        if git(dest, "rev-parse", "HEAD") != before:
            raise ContractError(f"Checkout changed during startup: {path}")
        if before != target:
            result = subprocess.run(["git", "-C", str(dest), "merge", "--ff-only", target])
            if result.returncode:
                raise ContractError(f"Provider {provider}: fast-forward failed for {path}; earlier checkouts may have advanced")
        if git(dest, "rev-parse", "HEAD") != target or git(dest, "status", "--porcelain"):
            raise ContractError(f"Fast-forward verification failed: {path}")
    for path, spec in records.items():
        print(path, spec["version"])
    print(f"VCS_STARTUP_PASS provider={provider}")



def native_export(root, data, projection, provider):
    """Export representable branch/tag names, never opaque commit hashes."""
    records = projection["repositories"]
    for path, spec in records.items():
        inspect_checkout(root, path, spec, provider, require_clean=True)
    for path, spec in records.items():
        dest = root / path
        branch = git(dest, "branch", "--show-current")
        declared_kind, declared_name = version_parts(spec["version"])
        if branch:
            inspect_branch(dest, path, branch)
            remote = remote_version(path, {**spec, "version": "refs/heads/" + branch}, provider)
            if git(dest, "rev-parse", "HEAD") != remote["commit"]:
                raise ContractError(f"Provider {provider}: branch {branch} for {path} is not at remote head; cannot export version")
            value = "refs/heads/" + branch if remote["ambiguous"] or is_semver(branch) else branch
        else:
            tags = git(dest, "tag", "--points-at", "HEAD").splitlines()
            if declared_kind == "tag" and declared_name in tags:
                selected = declared_name
            elif len(tags) == 1:
                selected = tags[0]
            else:
                raise ContractError(f"Cannot export detached checkout {path}: select an unambiguous release tag")
            remote = remote_version(path, {**spec, "version": "refs/tags/" + selected}, provider)
            inspect_tag(dest, path, remote, provider)
            value = selected if is_semver(selected) and not remote["ambiguous"] else "refs/tags/" + selected
        # A representable version on the selected provider does not prove that
        # other providers already contain it. Preserve all URLs and do not sync.
        data["repositories"][path]["version"] = value
    print(yaml.safe_dump(data, sort_keys=False), end="")



def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("operation", choices=("startup", "list", "status", "export"))
    parser.add_argument("-p", "--provider", required=True)
    parser.add_argument("-H", "--host", help="Override only the selected provider hostname")
    args = parser.parse_args()
    root = Path(os.environ["MISE_MONOREPO_ROOT"]).resolve()
    os.chdir(root)
    data, projection = load_manifest(root, args.provider, args.host)
    if args.operation == "startup":
        startup(root, projection, args.provider)
    elif args.operation == "list":
        for path, spec in projection["repositories"].items():
            print(path, spec["version"], args.provider, spec["url"])
    elif args.operation == "status":
        for path, spec in projection["repositories"].items():
            inspect_checkout(root, path, spec, args.provider)
        subprocess.run(["vcs", "status", *projection["repositories"]], check=True)
    else:
        native_export(root, data, projection, args.provider)


if __name__ == "__main__":
    try:
        main()
    except (ContractError, yaml.YAMLError, OSError, subprocess.CalledProcessError) as error:
        raise SystemExit(str(error))
