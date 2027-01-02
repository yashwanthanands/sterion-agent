"""Bounded static metadata from the committed Java workspace; never execute project code."""

import json
import re
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from pathlib import Path

from sterion_agent.environments.files import _parent, _path_parts, _read
from sterion_agent.environments.policy import CommandPolicyError, _unique_keys, validate_workspace_mount
from sterion_agent.utils.security import redact

INSPECT_PREFIX = "sterion-inspect "
_MAX_FILES = 1000
_MAX_BYTES = 16 * 1024**2
_MAX_DESCRIPTORS = 128
_MAX_OUTPUT = 8000
_DESCRIPTORS = {"pom.xml", "build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts"}
_ROLES = {
    "SpringBootApplication": "application",
    "RestController": "controller",
    "Controller": "controller",
    "RestControllerAdvice": "controller_advice",
    "ControllerAdvice": "controller_advice",
    "Service": "service",
    "Repository": "repository",
    "Component": "component",
    "Configuration": "configuration",
    "Entity": "entity",
}
_TEST_MARKERS = {
    "Test",
    "ParameterizedTest",
    "RepeatedTest",
    "TestFactory",
    "SpringBootTest",
    "WebMvcTest",
    "DataJpaTest",
    "ExtendWith",
    "TestConfiguration",
}
_WEB_MARKERS = {"RequestMapping", "GetMapping", "PostMapping", "PutMapping", "DeleteMapping", "PatchMapping"}
_TOKEN = re.compile(
    r"""//[^\n]*|/\*[\s\S]*?(?:\*/|\Z)|"{3}[\s\S]*?(?:"{3}|\Z)|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'"""
)
_IDENTIFIER = r"[A-Za-z_$][A-Za-z0-9_$]*"
_COORDINATE = re.compile(r"[A-Za-z0-9_.+\-]{1,120}\Z")
_DEPENDENCY = re.compile(
    r"""\b(api|implementation|compileOnly|runtimeOnly|testImplementation|testRuntimeOnly|testCompileOnly|annotationProcessor)\s*\(?\s*['"]([A-Za-z0-9_.+\-]+):([A-Za-z0-9_.+\-]+)(?::([A-Za-z0-9_.+\-]+))?['"]"""
)


def _mask(text: str, *, strings: bool) -> str:
    return _TOKEN.sub(
        lambda m: (
            "".join("\n" if c == "\n" else " " for c in m[0]) if strings or m[0].startswith(("//", "/*")) else m[0]
        ),
        text,
    )


def _safe_path(path: str) -> bool:
    try:
        _path_parts(path)
    except (CommandPolicyError, UnicodeError):
        return False
    return (
        all(c.isprintable() for c in path) and len(json.dumps(path, ensure_ascii=True)) <= 1000 and redact(path) == path
    )


def _literal(value: str | None) -> str | None:
    return value if value and _COORDINATE.fullmatch(value) and redact(value) == value else None


def _maven(text: str) -> dict:
    # Never parse an external or internal DTD, and never resolve Maven expressions.
    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)", text, re.I):
        raise ValueError("DTD is unsupported")
    root = ET.fromstring(text)
    for node in root.iter():
        node.tag = node.tag.split("}")[-1]
    if root.tag != "project":
        raise ValueError("Not a Maven project")
    parents = root.find("parent")
    spring = parents is not None and parents.findtext("groupId") == "org.springframework.boot"
    boot_versions = [_literal(parents.findtext("version"))] if spring and parents is not None else []
    dependencies = []
    for dep in root.findall("dependencies/dependency"):
        group, artifact = _literal(dep.findtext("groupId")), _literal(dep.findtext("artifactId"))
        if group and artifact:
            dependencies.append(
                {
                    "group": group,
                    "artifact": artifact,
                    "version": _literal(dep.findtext("version")),
                    "scope": _literal(dep.findtext("scope")) or "compile",
                }
            )
            spring |= group == "org.springframework.boot"
            if group == "org.springframework.boot":
                boot_versions.append(_literal(dep.findtext("version")))
    java = next(
        (
            v
            for key in ("java.version", "maven.compiler.release", "maven.compiler.source")
            if (v := _literal(root.findtext(f"properties/{key}")))
        ),
        None,
    )
    declared = [
        node.text.strip() for node in root.findall("modules/module") if node.text and _safe_path(node.text.strip())
    ]
    return {
        "spring_boot": spring,
        "spring_boot_version_hints": sorted({v for v in boot_versions if v}),
        "java_version_hint": java,
        "dependencies": dependencies,
        "declared_modules": declared[:50],
    }


def _gradle(text: str) -> dict:
    clean = _mask(text, strings=False)
    code = _mask(text, strings=True)
    dependencies = []
    for match in _DEPENDENCY.finditer(clean):
        if not code[match.start() : match.start() + len(match[1])].strip():
            continue
        scope, group, artifact, version = match.groups()
        if _literal(group) and _literal(artifact):
            dependencies.append({"group": group, "artifact": artifact, "version": _literal(version), "scope": scope})
    plugin = next(
        (
            match
            for match in re.finditer(
                r"""\bid\s*\(?\s*['"]org\.springframework\.boot['"]\s*\)?(?:\s+version\s*\(?\s*['"]([A-Za-z0-9_.+\-]+)['"])?""",
                clean,
            )
            if code[match.start() : match.start() + 2] == "id"
        ),
        None,
    )
    boot_deps = [d for d in dependencies if d["group"] == "org.springframework.boot"]
    spring = bool(plugin or boot_deps)
    boot_versions = [d["version"] for d in boot_deps]
    if plugin:
        boot_versions.append(_literal(plugin[1]))
    java = re.search(r"JavaLanguageVersion\.of\(\s*(\d{1,3})\s*\)|JavaVersion\.VERSION_(\d{1,3})\b", code)
    return {
        "spring_boot": spring,
        "spring_boot_version_hints": sorted({v for v in boot_versions if v}),
        "java_version_hint": next((g for g in java.groups() if g), None) if java else None,
        "dependencies": dependencies,
        "declared_modules": [],
    }


def _java(path: str, module: str, text: str) -> dict:
    clean = _mask(text, strings=True)
    annotations = set(re.findall(rf"@(?:{_IDENTIFIER}\.)*({_IDENTIFIER})\b", clean))
    roles = sorted({_ROLES[a] for a in annotations & _ROLES.keys()})
    if re.search(
        r"\b(?:extends|implements)\s+(?:[\w.]+\.)?(?:JpaRepository|CrudRepository|PagingAndSortingRepository|MongoRepository|ReactiveCrudRepository)\b",
        clean,
    ):
        roles = sorted(set(roles) | {"repository"})
    package = re.search(rf"\bpackage\s+({_IDENTIFIER}(?:\.{_IDENTIFIER})*)\s*;", clean)
    declared = re.search(rf"\b(?:class|interface|enum|record)\s+({_IDENTIFIER})\b", clean)
    relative = path if module == "." else path[len(module) + 1 :]
    kind = (
        "test"
        if relative.startswith(("src/test/java/", "src/integrationTest/java/", "src/it/java/"))
        else ("main" if relative.startswith("src/main/java/") else "other")
    )
    return {
        "path": path,
        "module": module,
        "kind": kind,
        "package": package[1][:250] if package else None,
        "type": declared[1][:120] if declared else None,
        "roles": roles,
        "web_annotations": sorted(annotations & _WEB_MARKERS),
        "test_annotations": sorted(annotations & _TEST_MARKERS),
    }


class JavaRepositoryIndex:
    """Analyze approved paths in an immutable committed baseline, lazily and within fixed budgets."""

    def __init__(self, root: Path, paths):
        validate_workspace_mount(root)
        self.paths = sorted(path for path in paths if _safe_path(path))
        self.modules: list[dict] = []
        self.sources: list[dict] = []
        self.dependencies: list[dict] = []
        self.skipped = 0
        self.truncated = False
        self._bytes = 0
        self._files = 0
        modules = {}
        descriptors = [p for p in self.paths if Path(p).name in _DESCRIPTORS]
        java_paths = [p for p in self.paths if p.endswith(".java")]
        for path in descriptors[:_MAX_DESCRIPTORS]:
            module = str(Path(path).parent)
            tool = "maven" if Path(path).name == "pom.xml" else "gradle"
            info = modules.setdefault(
                module,
                {
                    "module": module,
                    "tools": [],
                    "spring_boot": False,
                    "java_version_hints": [],
                    "spring_boot_version_hints": [],
                    "declared_modules": [],
                    "descriptors": [],
                    "main_files": 0,
                    "test_files": 0,
                },
            )
            if tool not in info["tools"]:
                info["tools"].append(tool)
            info["descriptors"].append(path)
            text = self._text(root, path)
            if text is None:
                continue
            try:
                data = _maven(text) if tool == "maven" else _gradle(text)
            except (ET.ParseError, ValueError):
                self.skipped += 1
                continue
            info["spring_boot"] |= data["spring_boot"]
            info["spring_boot_version_hints"] = sorted(
                set(info["spring_boot_version_hints"] + data["spring_boot_version_hints"])
            )[:20]
            if data["java_version_hint"] and data["java_version_hint"] not in info["java_version_hints"]:
                info["java_version_hints"].append(data["java_version_hint"])
            info["declared_modules"] = sorted(set(info["declared_modules"] + data["declared_modules"]))[:50]
            for dep in data["dependencies"]:
                if len(self.dependencies) >= 2000:
                    self.truncated = True
                    break
                self.dependencies.append({"module": module, "tool": tool, **dep})
        if len(descriptors) > _MAX_DESCRIPTORS:
            self.truncated = True
        for path in java_paths:
            if self._files >= _MAX_FILES or self._bytes >= _MAX_BYTES:
                self.truncated = True
                break
            module = next((str(p) for p in Path(path).parents if str(p) in modules), ".")
            text = self._text(root, path)
            if text is None:
                continue
            row = _java(path, module, text)
            self.sources.append(row)
            if module in modules and row["kind"] in {"main", "test"}:
                modules[module][row["kind"] + "_files"] += 1
        self.modules = sorted(modules.values(), key=lambda m: m["module"])
        self._link_tests()
        self.java_candidates = len(java_paths)
        self.descriptor_candidates = len(descriptors)

    def _text(self, root, path):
        if self._files >= _MAX_FILES or self._bytes >= _MAX_BYTES:
            self.truncated = True
            return None
        self._files += 1
        try:
            with _parent(root, _path_parts(path)) as (fd, name):
                text, info = _read(fd, name)
        except (CommandPolicyError, OSError, UnicodeError):
            self.skipped += 1
            return None
        self._bytes += info.st_size
        if self._bytes > _MAX_BYTES:
            self.truncated = True
            return None
        return redact(text)

    def _link_tests(self):
        candidates = defaultdict(list)
        for row in self.sources:
            if row["kind"] != "test" or not row["type"]:
                continue
            name = row["type"]
            key = re.sub(r"(?:IntegrationTest|Tests|Test|IT)$", "", name)
            if key == name:
                key = re.sub(r"^Test", "", name)
            candidates[row["module"], row["package"], key].append(row["path"])
        for row in self.sources:
            if row["kind"] == "main":
                row["candidate_tests"] = candidates[row["module"], row["package"], row["type"]][:5]

    def inspect(self, command: str) -> str:
        if len(command) > 4096:
            raise CommandPolicyError("Inspection request exceeds size limit.")
        try:
            request = json.loads(command[len(INSPECT_PREFIX) :], object_pairs_hook=_unique_keys)
        except (ValueError, RecursionError):
            raise CommandPolicyError("Invalid inspection JSON.") from None
        if not isinstance(request, dict) or not {"view"} <= request.keys() <= {
            "view",
            "module",
            "role",
            "prefix",
            "offset",
        }:
            raise CommandPolicyError("Inspection requires a view and optional filters/offset.")
        view = request["view"]
        if not isinstance(view, str) or view not in {"overview", "modules", "java", "dependencies", "paths"}:
            raise CommandPolicyError("Unknown inspection view.")
        offset = request.get("offset", 0)
        if type(offset) is not int or not 0 <= offset <= 10000:
            raise CommandPolicyError("Invalid inspection offset.")
        for field in ("module", "prefix"):
            if field in request:
                value = request[field]
                if not isinstance(value, str) or (value != "." and not _safe_path(value)):
                    raise CommandPolicyError("Invalid inspection path filter.")
        role = request.get("role")
        if "role" in request and (
            not isinstance(role, str) or role not in set(_ROLES.values()) | {"test", "main", "other"}
        ):
            raise CommandPolicyError("Unknown Java role filter.")
        allowed_filters = {
            "overview": set(),
            "modules": {"module", "offset"},
            "java": {"module", "role", "prefix", "offset"},
            "dependencies": {"module", "offset"},
            "paths": {"prefix", "offset"},
        }
        if not request.keys() - {"view"} <= allowed_filters[view]:
            raise CommandPolicyError("Filter is unsupported for this inspection view.")
        header = {
            "source": "committed_baseline",
            "view": view,
            "truncated_analysis": self.truncated,
            "skipped_files": self.skipped,
        }
        if view == "overview":
            counts = Counter(role for row in self.sources for role in row["roles"])
            result = header | {
                "tracked_paths": len(self.paths),
                "modules": len(self.modules),
                "java_candidates": self.java_candidates,
                "descriptor_candidates": self.descriptor_candidates,
                "java_analyzed": len(self.sources),
                "kinds": dict(Counter(row["kind"] for row in self.sources)),
                "roles": dict(counts),
                "dependency_declarations": len(self.dependencies),
                "note": "Static hints only; candidate tests are not measured coverage.",
            }
            return json.dumps(redact(result), ensure_ascii=True)
        if view == "paths":
            rows = [{"path": p} for p in self.paths]
        else:
            rows = {"modules": self.modules, "java": self.sources, "dependencies": self.dependencies}[view]
        if "module" in request:
            rows = [row for row in rows if row.get("module") == request["module"]]
        if "prefix" in request and request["prefix"] != ".":
            prefix = request["prefix"]
            rows = [row for row in rows if row["path"] == prefix or row["path"].startswith(prefix + "/")]
        if role:
            rows = [row for row in rows if row["kind"] == role or role in row["roles"]]
        return _page(header, rows, offset)


def _page(header, rows, offset):
    page = []
    total = len(rows)
    for row in rows[offset : offset + 20]:
        candidate = page + [row]
        result = header | {
            "total": total,
            "offset": offset,
            "items": candidate,
            "next_offset": offset + len(candidate) if offset + len(candidate) < total else None,
        }
        if len(json.dumps(redact(result), ensure_ascii=True)) > _MAX_OUTPUT:
            if not page:
                page.append({"omitted": "Entry exceeds inspection output limit."})
            break
        page.append(row)
    next_offset = offset + len(page)
    return json.dumps(
        redact(
            header
            | {
                "total": total,
                "offset": offset,
                "items": page,
                "next_offset": next_offset if next_offset < total else None,
            }
        ),
        ensure_ascii=True,
    )
