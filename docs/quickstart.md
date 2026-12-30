# Quick start

Requires Python 3.10+ and a Bash-compatible execution environment.

```bash
git clone https://github.com/yashwanthanands/sterion-agent.git
cd sterion-agent
pip install -e .
sterion --help
sterion-extra --help
sterion-extra config setup
sterion
```

Sterion is not published to a public package registry as part of this POC. Install from the source repository.

See [model configuration](models/quickstart.md), [CLI usage](usage/sterion.md), and [configuration](advanced/global_configuration.md). The default execution mode confirms non-whitelisted commands.

For developers, install `pip install -e '.[dev]'` and run the existing tests as appropriate. Paid API integration tests must not be run without explicit approval.
