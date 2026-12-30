# Sterion

**Enterprise AI Coding Agent** · Version 0.2.0

Sterion is a lightweight, modular coding-agent proof of concept for the proposed Sopra Steria engineering initiative. It is based on [mini-SWE-agent](https://github.com/SWE-agent/mini-swe-agent), not an independently trained AI model.

## Getting started

Requires Python 3.10+ and a compatible execution environment (Bash or a supported container runtime).

```bash
git clone https://github.com/yashwanthanands/sterion-agent.git
cd sterion-agent
pip install -e .
sterion --help
sterion-extra --help
sterion-extra config setup
sterion
```

The package is installed from source during this POC; public registry publication is not configured.

## Configuration

The default configuration directory is `~/.sterion`. Set `STERION_GLOBAL_CONFIG_DIR` to override it. The setup utility writes model configuration to `.env` inside that directory. Configure only approved models and credentials; do not commit API keys. Use masked credential prompts instead of placing secrets on the command line. See [credential handling and limitations](docs/advanced/global_configuration.md#credential-handling-phase-21).

```bash
sterion-extra config set STERION_MODEL_NAME "azure/your-deployment-name"
sterion -c sterion.yaml --task "Review the project structure"
```

The default execution mode requests approval for commands. The local execution environment runs with your user privileges; use appropriate isolation and avoid sensitive repositories without authorization.

## Developer setup

```bash
pip install -e '.[dev]'
pytest -m "not slow" tests/ --ignore=tests/test_fire.py --ignore=tests/environments/test_docker.py --ignore=tests/environments/test_singularity.py --ignore=tests/environments/extra/test_swerex_docker.py --ignore=tests/environments/extra/test_bubblewrap.py
```

Some environment and integration tests require external tools or provider credentials. Review the existing suite before running it. Never run provider integration or paid API tests without explicit approval. The pull request workflow runs the non-slow offline suite, including mocked model tests. Missing optional environment SDKs are skipped.

## Documentation

- [Quick start](docs/quickstart.md)
- [CLI usage](docs/usage/sterion.md)
- [Configuration](docs/advanced/global_configuration.md)
- [Model setup](docs/models/quickstart.md)
- [Architecture](docs/advanced/control_flow.md)
- [Migration from mini-SWE-agent](docs/advanced/v2_migration.md)

## Attribution

Sterion is a fork of **mini-SWE-agent**, originally authored by Kilian A. Lieret and Carlos E. Jimenez, and their contributors. The original [MIT license and copyright notice](LICENSE.md) are retained. Upstream research and benchmark results are attributable to the original project; Sterion does not claim those results as independently validated.

This is a POC, not an officially approved or production-ready Sopra Steria release.
