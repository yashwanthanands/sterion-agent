# `sterion-extra config`

!!! abstract "Overview"

    * `sterion-extra config` is a utility to manage the global configuration file.
    * Quickly start the it with `sterion-extra config` or `sterion-extra config`.

## Commands

### `setup`

Interactive setup wizard that helps you configure your default model and API keys.

```bash
sterion-extra config setup
```

This will prompt you for:

1. Your default model (e.g., `anthropic/claude-sonnet-4-5-20250929`)
2. Your API key name and value (e.g., `ANTHROPIC_API_KEY`)

### `set`

Set a specific key in the global config file.

```bash
# example: set default model
sterion-extra config set STERION_MODEL_NAME anthropic/claude-sonnet-4-5-20250929
# or interactively
sterion-extra config set
```

### `unset`

Remove a key from the global config file.

```bash
sterion-extra config unset STERION_MODEL_NAME
```

### `edit`

Open the global config file in your default editor (uses `$EDITOR` or `nano`).

```bash
sterion-extra config edit
```

## Configuration keys

For more configuration options, see [global configuration](../advanced/global_configuration.md).

## Implementation

??? note "Run script"

    - [Read on GitHub](https://github.com/yashwanthanands/sterion-agent/blob/main/src/sterion_agent/run/utilities/config.py)
    - [API reference](../reference/run/config.md)

    ```python
    --8<-- "src/sterion_agent/run/utilities/config.py"
    ```

{% include-markdown "../_footer.md" %}
