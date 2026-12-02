"""Publish the current GitHub push after the workflow tests pass."""

import hashlib
import os
import re
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import quote


NUMBER = r"(?:0|[1-9][0-9]*)"
VERSION = re.compile(rf"v({NUMBER})\.({NUMBER})\.({NUMBER})")
FEATURE = re.compile(r"feature/(.+)/([1-9][0-9]*)")
DOCKER_TAG = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")
VERSION_LABEL = "org.opencontainers.image.version"
REVISION_LABEL = "org.opencontainers.image.revision"
RUN_LABEL = "io.github.actions.run-number"


def version(tag):
    match = VERSION.fullmatch(tag)
    return tuple(map(int, match.groups())) if match else None


def branch_tag(name):
    if (DOCKER_TAG.fullmatch(name) and name not in {"latest", "dev"}
            and not version(name) and not name.startswith("branch-")):
        return name
    # Reserve a namespace for converted names. A slash becomes a dot, an
    # original dot becomes _2e, so e.g. a/b and a.b always get separate tags.
    def escape(match):
        return "".join(f"_{byte:02x}" for byte in match[0].encode())

    escaped = re.sub(r"[^A-Za-z0-9/-]", escape, name).replace("/", ".")
    tag = f"branch-{escaped}"
    if len(tag) > 128:
        checksum = hashlib.sha256(name.encode()).hexdigest()[:20]
        tag = f"{tag[:106]}__{checksum}"
    return tag


def previous_tag(current, reachable):
    current_version = version(current)
    feature = FEATURE.fullmatch(current)
    if feature:
        earlier = [tag for tag in reachable if (match := FEATURE.fullmatch(tag))
                   and match[1] == feature[1] and int(match[2]) < int(feature[2])]
        if earlier:
            return max(earlier, key=lambda tag: int(tag.rsplit("/", 1)[1]))
    stable = [tag for tag in reachable if (value := version(tag)) and (not current_version or value < current_version)]
    return max(stable, key=version, default=None)


def output(*args):
    return subprocess.check_output(args, text=True).strip()


def package_missing(image):
    # GHCR can deny pulls altogether before the repository's first package
    # exists. Check with the authenticated Packages API before bootstrapping.
    owner, package = image.removeprefix("ghcr.io/").split(":", 1)[0].split("/", 1)
    owner_type = output("gh", "api", f"repos/{os.environ['GITHUB_REPOSITORY']}", "--jq", ".owner.type")
    scope = "orgs" if owner_type == "Organization" else "users"
    endpoint = f"{scope}/{owner}/packages/container/{quote(package, safe='')}"
    result = subprocess.run(["gh", "api", "--include", endpoint], capture_output=True, text=True)
    return result.returncode != 0 and bool(re.match(r"HTTP/\S+ 404\b", result.stdout))


def pull_image(image):
    pull = subprocess.run(["docker", "pull", "--quiet", image], capture_output=True, text=True)
    if pull.returncode:
        error = pull.stderr.lower().strip()
        if "manifest unknown" in error or "name unknown" in error or error.endswith(f"{image}: not found"):
            return False
        if "denied" in error and package_missing(image):
            return False
        raise RuntimeError(f"Cannot read published image {image}: {pull.stderr.strip()}")
    return True


def image_label(image, label):
    return output("docker", "image", "inspect", "--format", '{{index .Config.Labels "' + label + '"}}', image)


def current_label(image, label):
    return image_label(image, label) if pull_image(image) else ""


def is_current_push(ref, head):
    # Annotated tags have both an object ID and a peeled commit ID.
    refs = output("git", "ls-remote", "origin", ref, ref + "^{}")
    remote = {name: sha for sha, name in (line.split("\t") for line in refs.splitlines())}
    return remote.get(ref + "^{}", remote.get(ref)) == head


def release(tag, newest):
    if subprocess.run(["gh", "release", "view", tag], stdout=subprocess.DEVNULL).returncode == 0:
        return  # A retry preserves the existing release and any edited notes.
    previous = previous_tag(tag, output("git", "tag", "--merged", "HEAD").splitlines())
    commits = output("git", "log", "--format=- %s (%h)", f"refs/tags/{previous}..HEAD" if previous else "HEAD")
    with TemporaryDirectory() as tmp:
        notes = Path(tmp, "notes.md")
        notes.write_text("## Изменения\n\n" + (commits or f"Состав коммитов совпадает с `{previous}`.") + "\n")
        args = ["gh", "release", "create", tag, "--verify-tag", "--title", tag, "--notes-file", str(notes)]
        args += ["--prerelease", "--latest=false"] if FEATURE.fullmatch(tag) else [f"--latest={str(newest).lower()}"]
        subprocess.run(args, check=True)


def main():
    env = os.environ
    ref = env["GITHUB_REF_NAME"]
    branch = env["GITHUB_REF_TYPE"] == "branch"
    stable = version(ref) if not branch else None
    if branch and ref == "main":
        return
    if not branch and not stable and not FEATURE.fullmatch(ref):
        raise SystemExit("Expected vMAJOR.MINOR.PATCH or feature/<name>/<positive number>")
    if stable and not DOCKER_TAG.fullmatch(ref):
        raise SystemExit("The version exceeds the 128-character Docker tag limit")

    # GitHub keeps repository name casing, while OCI repository paths must be lowercase.
    image = env["IMAGE"].lower()
    head = output("git", "rev-parse", "HEAD")
    subprocess.run(["docker", "login", "ghcr.io", "-u", env["GITHUB_ACTOR"], "--password-stdin"],
                   input=env["GH_TOKEN"], text=True, check=True)
    pinned = f"{image}:{ref}"
    if stable and pull_image(pinned):
        if image_label(pinned, REVISION_LABEL) != head:
            raise SystemExit(f"The published {ref} has a different source revision")
        build = pinned
    else:
        build = "ace-panel-build"
        subprocess.run(["docker", "build", "-t", build,
                        "--build-arg", f"PANEL_BUILD_VERSION={ref}", "--build-arg", f"PANEL_BUILD_COMMIT={head}",
                        "--label", f"org.opencontainers.image.source={env['GITHUB_SERVER_URL']}/{env['GITHUB_REPOSITORY']}",
                        "--label", f"{REVISION_LABEL}={head}", "--label", f"{VERSION_LABEL}={ref}",
                        "--label", f"{RUN_LABEL}={env['GITHUB_RUN_NUMBER']}", "."], check=True)

    if not is_current_push(env["GITHUB_REF"], head):
        print("The ref was moved or deleted. Skipping publication.")
        return

    def push(tag):
        target = f"{image}:{tag}"
        subprocess.run(["docker", "tag", build, target], check=True)
        subprocess.run(["docker", "push", target], check=True)

    if branch:
        push(branch_tag(ref))
        return

    # Runs can finish out of push order. Compare under the release job lock.
    if stable:
        if build != pinned:
            push(ref)
        published = version(current_label(f"{image}:latest", VERSION_LABEL))
        newest = published is None or stable >= published
        if newest:
            push("latest")
    else:
        previous_run = current_label(f"{image}:dev", RUN_LABEL)
        newest = not previous_run.isdecimal() or int(env["GITHUB_RUN_NUMBER"]) >= int(previous_run)
        if newest:
            push("dev")
    release(ref, newest)


if __name__ == "__main__":
    main()
