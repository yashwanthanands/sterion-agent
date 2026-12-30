# `sterion`

!!! abstract "Overview"

    * `sterion` is a REPL-style interactive command line interface for using Sterion in the local environment (as opposed to workflows that require sandboxing or large scale batch processing).

<figure markdown="span">
  <div class="gif-container gif-container-styled" data-glightbox-disabled>
  </div>
</figure>


## Command line options

Useful switches:

- `-h`/`--help`: Show help
- `-t`/`--task`: Specify a task to run (else you will be prompted)
- `-c`/`--config`: Specify a config file to use, else we will use [`sterion.yaml`](https://github.com/yashwanthanands/sterion-agent/blob/main/src/sterion_agent/config/sterion.yaml) or the config `STERION_CONFIG_PATH` environment variable (see [global configuration](../advanced/global_configuration.md)).
  It's enough to specify the name of the config file, e.g., `-c sterion.yaml` (see [global configuration](../advanced/global_configuration.md) for how it is resolved).
- `-m`/`--model`: Specify a model to use, else we will use the model `STERION_MODEL_NAME` environment variable (see [global configuration](../advanced/global_configuration.md))
- `-y`/`--yolo`: Start in `yolo` mode (see below)

## Modes of operation

`sterion` provides three different modes of operation

- `confirm` (`/c`): The LM proposes an action and the user is prompted to confirm (press Enter) or reject (enter a rejection message)
- `yolo` (`/y`): The action from the LM is executed immediately without confirmation
- `human` (`/u`): The user takes over to type and execute commands

You can switch between the modes with the `/c`, `/y`, and `/u` commands that you can enter any time the agent is waiting for input.
You can also press `Ctrl+C` to interrupt the agent at any time, allowing you to switch between modes.

`sterion` starts in `confirm` mode by default. To start in `yolo` mode, you can add `-y`/`--yolo` to the command line.

## Miscellaneous tips

- `sterion` saves the full history of your last run to your global config directory.
  The path to the directory is printed when you start `sterion`.

## Implementation

??? note "Default config"

    - [Read on GitHub](https://github.com/yashwanthanands/sterion-agent/blob/main/src/sterion_agent/config/sterion.yaml)

    ```yaml
    --8<-- "src/sterion_agent/config/sterion.yaml"
    ```

??? note "Run script"

    - [Read on GitHub](https://github.com/yashwanthanands/sterion-agent/blob/main/src/sterion_agent/run/sterion.py)
    - [API reference](../reference/run/sterion.md)

    ```python
    --8<-- "src/sterion_agent/run/sterion.py"
    ```

??? note "Agent class"

    - [Read on GitHub](https://github.com/yashwanthanands/sterion-agent/blob/main/src/sterion_agent/agents/interactive.py)
    - [API reference](../reference/agents/interactive.md)

    ```python
    --8<-- "src/sterion_agent/agents/interactive.py"
    ```

{% include-markdown "../_footer.md" %}