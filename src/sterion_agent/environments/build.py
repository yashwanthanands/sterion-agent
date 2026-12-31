"""Policy-controlled, offline Java 21 builds in disposable validation copies."""

import os
import re
import shutil
import stat
import tempfile
from contextlib import contextmanager
from pathlib import Path

from sterion_agent.environments.files import _path_parts
from sterion_agent.environments.policy import CommandPolicyError, java_build_policy, validate_workspace_mount
from sterion_agent.environments.workspace import DisposableWorkspace, _manifest

JDK_ROOT = Path("/usr/lib/jvm")
TOOL_ROOT = Path("/usr/bin")
MAX_CACHE_BYTES = 2 * 1024**3
MAX_CACHE_FILES = 100_000
BUILD_COMMAND = "sterion-build"
DIRECT_BUILD_TOOLS = frozenset({"mvn", "mvnDebug", "mvnw", "gradle", "gradlew"})
_GOALS = {
    "maven": {"compile": "compile", "test": "test", "verify": "verify"},
    "gradle": {"compile": "classes", "test": "test", "verify": "check"},
}
_DESCRIPTORS = {
    "maven": ("pom.xml",),
    "gradle": ("build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts"),
}


def _project(root: Path, relative: str) -> Path:
    if relative == ".":
        return root
    parts = _path_parts(relative)
    project = root
    for part in parts:
        project /= part
        if project.is_symlink() or not project.is_dir():
            raise CommandPolicyError("Java build project must be a regular workspace directory.")
    return project


def _descriptor(path: Path) -> bool:
    if path.is_symlink():
        raise CommandPolicyError("Linked build descriptors are not supported.")
    return path.is_file()


def detect(project: Path) -> str:
    systems = []
    spring = False
    for tool, names in _DESCRIPTORS.items():
        for name in names:
            descriptor = project / name
            if _descriptor(descriptor):
                systems.append(tool)
                with descriptor.open("rb") as stream:
                    spring |= b"org.springframework.boot" in stream.read(128 * 1024)
    return (
        "Build systems: "
        + (", ".join(sorted(set(systems))) or "none")
        + "; Spring Boot marker: "
        + ("yes" if spring else "not found")
    )


def parse_build(argv: tuple[str, ...]) -> tuple[str, str, str]:
    if len(argv) in (2, 3) and argv[1] == "detect":
        return "detect", "detect", argv[2] if len(argv) == 3 else "."
    if len(argv) not in (3, 4) or argv[1] not in _GOALS or argv[2] not in _GOALS[argv[1]]:
        raise CommandPolicyError(
            "Use sterion-build detect or sterion-build maven|gradle compile|test|verify [relative-project]."
        )
    return argv[1], argv[2], argv[3] if len(argv) == 4 else "."


def _jdk(path: str) -> Path:
    home = Path(path).resolve()
    try:
        if not home.is_relative_to(JDK_ROOT.resolve()) or not home.is_dir():
            raise CommandPolicyError("Java home must be an administrator-installed JDK under /usr/lib/jvm.")
        release = (home / "release").read_text(encoding="utf-8")
        if not re.search(r'^JAVA_VERSION="21(?:[.+"-])', release, re.MULTILINE):
            raise CommandPolicyError("Enterprise build requires Java 21.")
        for name in ("java", "javac"):
            executable = home / "bin" / name
            if (
                not executable.resolve().is_relative_to(home)
                or not executable.is_file()
                or not os.access(executable, os.X_OK)
            ):
                raise CommandPolicyError("Enterprise build requires a complete Java 21 JDK, including javac.")
    except (OSError, UnicodeError):
        raise CommandPolicyError("Java 21 JDK metadata is unavailable.") from None
    return home


def _seed(path: str, workspace: DisposableWorkspace, name: str) -> Path:
    source = Path(path)
    resolved = source.resolve()
    if (
        source.is_symlink()
        or resolved.name != name
        or not resolved.is_dir()
        or any(
            resolved.is_relative_to(p) or p.is_relative_to(resolved) for p in (workspace.source, workspace.directory)
        )
    ):
        raise CommandPolicyError(
            "Dependency seed must be a dedicated repository or modules-2 directory outside the source and session."
        )
    validate_workspace_mount(resolved)
    files = total = 0
    for directory, dirs, names in os.walk(resolved, followlinks=False):
        for entry in dirs + names:
            item = Path(directory) / entry
            info = item.lstat()
            if stat.S_ISDIR(info.st_mode):
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise CommandPolicyError("Dependency seed contains links or special files.")
            files += 1
            total += info.st_size
            if files > MAX_CACHE_FILES or total > MAX_CACHE_BYTES:
                raise CommandPolicyError("Dependency seed exceeds enterprise cache limits.")
    return resolved


def _copy_seed(seed: Path, destination: Path):
    shutil.copytree(seed, destination, ignore=shutil.ignore_patterns("*.lock", "*.lastUpdated", "gc.properties"))
    for directory, dirs, files in os.walk(destination):
        Path(directory).chmod(0o700)
        for name in dirs:
            (Path(directory) / name).chmod(0o700)
        for name in files:
            (Path(directory) / name).chmod(0o600)


def _maven_config(root: Path, project: Path) -> None:
    # Maven may read project-local options before processing the fixed offline arguments.
    for directory in (project, *project.parents):
        if not directory.is_relative_to(root):
            break
        for name in ("maven.config", "jvm.config", "extensions.xml"):
            if (directory / ".mvn" / name).exists() or (directory / ".mvn" / name).is_symlink():
                raise CommandPolicyError("Project-local Maven launch configuration is not allowed in managed builds.")


@contextmanager
def prepare_build(workspace: DisposableWorkspace, tool: str, goal: str, relative: str):
    policy = java_build_policy()
    home = _jdk(policy["java_home"])
    executable = TOOL_ROOT / ("mvn" if tool == "maven" else "gradle")
    if (
        not executable.resolve().is_relative_to(TOOL_ROOT.parent.resolve())
        or not executable.is_file()
        or not os.access(executable, os.X_OK)
    ):
        raise CommandPolicyError(
            "Administrator-installed build tool is unavailable; repository wrappers are not executed."
        )
    project = _project(workspace.root, relative)
    if not any(_descriptor(project / name) for name in _DESCRIPTORS[tool]):
        raise CommandPolicyError("Selected build system descriptor was not found in the project directory.")
    _manifest(workspace.root)  # Reject links, special files and oversized input before copying.
    if tool == "maven":
        _maven_config(workspace.root, project)
    key, name = ("maven_repository", "repository") if tool == "maven" else ("gradle_modules", "modules-2")
    if key not in policy:
        raise CommandPolicyError("Selected build system has no approved offline dependency seed.")
    seed = _seed(policy[key], workspace, name)
    with tempfile.TemporaryDirectory(prefix="build-", dir=workspace.directory) as directory:
        directory = Path(directory)
        draft, cache, config = directory / "draft", directory / "cache", directory / "config"
        shutil.copytree(workspace.root, draft)
        cache.mkdir()
        config.mkdir()
        (cache / "home").mkdir()
        if tool == "maven":
            _copy_seed(seed, cache / "repository")
            (config / "settings.xml").write_text(
                '<settings xmlns="http://maven.apache.org/SETTINGS/1.0.0"><offline>true</offline></settings>',
                encoding="utf-8",
            )
            args = [
                str(executable),
                "--offline",
                "--batch-mode",
                "--no-transfer-progress",
                "--settings",
                "/sterion-build-config/settings.xml",
                "--global-settings",
                "/sterion-build-config/settings.xml",
                "-Dmaven.repo.local=/sterion-build-cache/repository",
                _GOALS[tool][goal],
            ]
        else:
            (cache / "gradle/caches").mkdir(parents=True)
            _copy_seed(seed, cache / "gradle/caches/modules-2")
            args = [
                str(executable),
                "--offline",
                "--no-daemon",
                "--console=plain",
                "--no-build-cache",
                "-Dorg.gradle.java.installations.auto-download=false",
                "--gradle-user-home",
                "/sterion-build-cache/gradle",
                _GOALS[tool][goal],
            ]
        yield draft, cache, config, home, args, policy.get("timeout_seconds", 180)
