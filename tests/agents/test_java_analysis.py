import json

import pytest

from sterion_agent.agents.java_analysis import INSPECT_PREFIX, JavaRepositoryIndex
from sterion_agent.environments.policy import CommandPolicyError


def write_files(root, files):
    for relative, text in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return list(files)


def inspect(index, **request):
    raw = index.inspect(INSPECT_PREFIX + json.dumps(request))
    assert len(raw) <= 8000
    return json.loads(raw)


@pytest.fixture
def sample(tmp_path):
    files = {
        "pom.xml": """<project xmlns="http://maven.apache.org/POM/4.0.0">
          <parent><groupId>org.springframework.boot</groupId><artifactId>spring-boot-starter-parent</artifactId><version>4.0.0</version></parent>
          <properties><java.version>21</java.version></properties><modules><module>orders</module></modules>
        </project>""",
        "orders/pom.xml": """<project><dependencies>
           <dependency><groupId>org.springframework.boot</groupId><artifactId>spring-boot-starter-web</artifactId></dependency>
           <dependency><groupId>org.junit.jupiter</groupId><artifactId>junit-jupiter</artifactId><version>5.12.0</version><scope>test</scope></dependency>
        </dependencies></project>""",
        "inventory/build.gradle.kts": """plugins { id("org.springframework.boot") version "4.0.0" }
           java { toolchain { languageVersion = JavaLanguageVersion.of(21) } }
           dependencies { implementation("org.springframework.boot:spring-boot-starter-data-jpa")
           testImplementation("org.junit.jupiter:junit-jupiter:5.12.0") }
           // implementation("fake:comment:1")
           val example = "implementation('fake:string:1')" """,
        "orders/src/main/java/example/OrderController.java": """package example;
           @org.springframework.web.bind.annotation.RestController
           public class OrderController { @GetMapping("/orders") public void get() {}
           String fake = "@Service @Repository class Other";
           // @Entity
           /* @Configuration */
           }""",
        "orders/src/main/java/example/OrderService.java": "package example; @Service class OrderService {}",
        "orders/src/main/java/example/OrderRepository.java": "package example; interface OrderRepository extends JpaRepository<Order, Long> {}",
        "orders/src/main/java/example/Order.java": "package example; @Entity record Order(String id) {}",
        "orders/src/test/java/example/OrderControllerTest.java": "package example; @WebMvcTest class OrderControllerTest { @Test void test() {} }",
        "inventory/src/test/java/example/OrderControllerTest.java": "package example; class OrderControllerTest { @Test void test() {} }",
        "orders/src/main/resources/application.yml": "password: very-private-synthetic-value",
        "orders/credentials/A.java": "@Service class NeverIndex {}",
        ".env": "TOKEN=very-private-synthetic-value",
        "unrelated.txt": "not a Java source",
    }
    return JavaRepositoryIndex(tmp_path, write_files(tmp_path, files))


def test_multimodule_metadata_and_candidate_tests(sample):
    overview = inspect(sample, view="overview")
    assert overview["modules"] == 3 and overview["java_analyzed"] == 6
    assert overview["roles"] == {"controller": 1, "service": 1, "repository": 1, "entity": 1}
    assert overview["kinds"] == {"main": 4, "test": 2}
    assert "not measured coverage" in overview["note"]
    modules = {item["module"]: item for item in inspect(sample, view="modules")["items"]}
    assert modules["."]["declared_modules"] == ["orders"]
    assert modules["."]["java_version_hints"] == ["21"]
    assert modules["."]["spring_boot_version_hints"] == ["4.0.0"]
    assert modules["inventory"]["tools"] == ["gradle"]
    assert modules["inventory"]["java_version_hints"] == ["21"]
    assert modules["inventory"]["spring_boot_version_hints"] == ["4.0.0"]
    assert modules["orders"]["main_files"] == 4 and modules["orders"]["test_files"] == 1
    controller = inspect(sample, view="java", module="orders", role="controller")["items"][0]
    assert controller["type"] == "OrderController"
    assert controller["roles"] == ["controller"] and controller["web_annotations"] == ["GetMapping"]
    assert controller["candidate_tests"] == ["orders/src/test/java/example/OrderControllerTest.java"]
    assert inspect(sample, view="java", role="repository")["items"][0]["type"] == "OrderRepository"
    tests = inspect(sample, view="java", module="orders", role="test")["items"]
    assert tests[0]["test_annotations"] == ["Test", "WebMvcTest"]


def test_dependencies_literal_only_and_no_secret_content(sample):
    deps = inspect(sample, view="dependencies")["items"]
    assert len(deps) == 4
    assert {d["artifact"] for d in deps} == {"spring-boot-starter-web", "spring-boot-starter-data-jpa", "junit-jupiter"}
    assert {d["scope"] for d in deps} == {"compile", "test", "implementation", "testImplementation"}
    result = json.dumps(inspect(sample, view="paths"))
    assert ".env" not in result and "credentials" not in result and "very-private-synthetic" not in result
    assert "application.yml" in result
    assert "very-private-synthetic" not in json.dumps(inspect(sample, view="java"))


@pytest.mark.parametrize(
    "filters",
    [
        {"view": "unknown"},
        {"view": []},
        {"view": "java", "module": "../outside"},
        {"view": "paths", "prefix": ".git"},
        {"view": "java", "offset": True},
        {"view": "overview", "offset": 1},
        {"view": "dependencies", "role": "test"},
        {"view": "java", "role": []},
        {"view": "paths", "foo": 1},
    ],
)
def test_bad_inspection_filters(sample, filters):
    with pytest.raises(CommandPolicyError):
        inspect(sample, **filters)


def test_pagination_can_reach_files_after_first_hundred(tmp_path):
    paths = write_files(
        tmp_path, {f"src/main/java/example/Type{i:03}.java": f"class Type{i:03} {{}}" for i in range(110)}
    )
    index = JavaRepositoryIndex(tmp_path, paths)
    seen = []
    offset = 0
    while offset is not None:
        page = inspect(index, view="paths", prefix="src/main/java", offset=offset)
        seen.extend(row["path"] for row in page["items"])
        offset = page["next_offset"]
    assert seen == sorted(paths) and len(seen) == 110
    assert inspect(index, view="java", offset=100)["items"][0]["type"] == "Type100"


def test_unsafe_xml_and_file_reads_are_skipped(tmp_path):
    paths = write_files(
        tmp_path,
        {
            "bad/pom.xml": '<!DOCTYPE project [<!ENTITY dummy "bogus">]><project>&dummy;</project>',
            "broken/pom.xml": "<project>",
            "Big.java": "x" * (129 * 1024),
            "Safe.java": 'class Safe { String text = "@Service"; }',
        },
    )
    (tmp_path / "Linked.java").symlink_to(tmp_path / "Safe.java")
    index = JavaRepositoryIndex(tmp_path, paths + ["Linked.java"])
    overview = inspect(index, view="overview")
    assert overview["skipped_files"] == 4 and overview["java_analyzed"] == 1
    assert inspect(index, view="java")["items"][0]["roles"] == []


def test_descriptor_budget_reports_partial_analysis(tmp_path):
    paths = write_files(tmp_path, {f"module{i:03}/pom.xml": "<project/>" for i in range(130)})
    overview = inspect(JavaRepositoryIndex(tmp_path, paths), view="overview")
    assert overview["descriptor_candidates"] == 130
    assert overview["modules"] == 128 and overview["truncated_analysis"] is True
