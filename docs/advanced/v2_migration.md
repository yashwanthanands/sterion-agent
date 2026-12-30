# Migrating to Sterion 0.1.0

Sterion is a clean rebrand of the upstream mini-SWE-agent code. Legacy CLI commands and configuration names are not supported.

| Upstream | Sterion |
| --- | --- |
| mini | sterion |
| mini-extra / mini-e | sterion-extra |
| minisweagent | sterion_agent |
| mini-swe-agent | sterion-agent |
| MSWEA_* | STERION_* |
| MSWEA_MINI_CONFIG_PATH | STERION_CONFIG_PATH |
| mini.yaml | sterion.yaml |
| mini_textbased.yaml | sterion_textbased.yaml |
| mini_version | sterion_version |
| mini-swe-agent-1.1 | sterion-agent-1.1 |

The default configuration directory is `~/.sterion`. The CLI warns once per process if it detects `~/.config/mini-swe-agent`, the platform-specific upstream configuration directory (resolved by `platformdirs.user_config_dir("mini-swe-agent")`), or an `MSWEA_*` environment variable; legacy settings are not read or automatically migrated. Copy only approved settings manually, renaming environment variables. Provider API key names remain unchanged.

Update imports, entry points, YAML class references, and external tooling that consumes trajectory metadata. Existing trajectory files are not automatically migrated. For historical upstream changes, see the [mini-SWE-agent migration guide](https://mini-swe-agent.com/latest/advanced/v2_migration/).
