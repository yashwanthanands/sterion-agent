# Global configuration

!!! abstract "Configuring Sterion"

    * This guide shows how to configure the `sterion` agent's global settings (API keys, default model, etc.).
      Basically anything that is set as environment variables or similar.
    * You should already be familiar with the [quickstart guide](../quickstart.md).
    * For more agent specific settings, see the [yaml configuration file guide](yaml_configuration.md).

!!! tip "Setting up models"

    Setting up models is also covered in the [quickstart guide](../quickstart.md).

## Setting global configuration

All global configuration can be either set as environment variables, or in the `.env` file (the exact location is printed when you run `sterion`).
Environment variables take precedence over variables set in the `.env` file. Importing the package as a library does not print a startup banner. Configured global cost and call limits are printed by the coding and benchmark CLIs, not by library imports. Set `STERION_SILENT_STARTUP=1` to hide the CLI banner and limit summary; the legacy-configuration warning is separate and goes to stderr.

We provide several helper functions to update the global configuration.

For example, to set the default model and API keys, you can run:

```bash
sterion-extra config setup
```

or to update specific settings:

```
sterion-extra config set KEY VALUE
# e.g.,
sterion-extra config set STERION_MODEL_NAME "anthropic/claude-sonnet-4-5-20250929"
sterion-extra config set ANTHROPIC_API_KEY "sk-..."
```

or to unset a key:

```bash
sterion-extra config unset KEY
# e.g.,
sterion-extra config unset ANTHROPIC_API_KEY
```

You can also edit the `.env` file directly and we provide a helper function for that:

```bash
sterion-extra config edit
```

To set environment variables (recommended for temporary experimentation or API keys):

```bash
export KEY="value"
# windows:
setx KEY "value"
```

## Models, keys, costs

!!! tip "See also"

    Read the [quickstart guide](../quickstart.md) first—it already covers most of this.

```bash
# Default model name
# (default: not set)
STERION_MODEL_NAME="anthropic/claude-sonnet-4-5-20250929"
```

To ignore errors from cost tracking checks (for example for free models), set:

```bash
# CAREFUL: This can lead to unmanaged spending!
STERION_COST_TRACKING="ignore_errors"
```

To register extra models to litellm (see [local models](../models/local_models.md) for more details), you can either specify the path in the agent file, or set

```bash
LITELLM_MODEL_REGISTRY_PATH="/path/to/your/model/registry.json"
```

Global cost limits:

```bash
# Global limit on number of model calls (0 = no limit)
# (default: 0)
STERION_GLOBAL_CALL_LIMIT="100"

# Global cost limit in dollars (0 = no limit)
# (default: 0)
STERION_GLOBAL_COST_LIMIT="10.00"

# Number of retry attempts for model API calls
# (default: 10)
STERION_MODEL_RETRY_STOP_AFTER_ATTEMPT="10"
```

## Default config files

```bash
# Set a custom directory for agent config files in addition to the builtin ones
# This allows to specify them by names
STERION_CONFIG_DIR="/path/to/your/own/config/dir"

# Config path for sterion run script
# (default: package_dir / "config" / "sterion.yaml")
STERION_CONFIG_PATH="/path/to/your/own/config"

# Custom style path for trajectory inspector
# (default: package_dir / "config" / "inspector.tcss")
STERION_INSPECTOR_STYLE_PATH="/path/to/your/inspector/style.tcss"
```

### Settings for environments

```bash
# Path/name to the singularity/apptainer executable
# (default: "singularity")
STERION_SINGULARITY_EXECUTABLE="singularity"

# Path/name to the docker executable
# (default: "docker")
STERION_DOCKER_EXECUTABLE="docker"

# Path/name to the bubblewrap executable
# (default: "bwrap")
STERION_BUBBLEWRAP_EXECUTABLE="bwrap"
```

## Default run files

```bash
# Default run script entry point for the main CLI
# (default: "sterion_agent.run.sterion")
STERION_DEFAULT_RUN="sterion_agent.run.sterion"
```

{% include-markdown "_footer.md" %}
