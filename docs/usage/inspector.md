# Inspector: Browse agent trajectories

!!! abstract "Overview"

    * The `inspector` is a tool that allows you to browse `.traj.json` files that show the history of a Sterion run.
    * Quickly start it with `sterion-extra i` or `sterion-extra inspector`.
    * See [output files](output_files.md) for the trajectory file format.
    * Alternative: [jless](https://jless.io/) is a great command-line JSON viewer for browsing trajectories.

<figure markdown="span">
  <div class="gif-container gif-container-styled" data-glightbox-disabled>
  </div>
</figure>

## Usage

```bash
# Find all .traj.json files recursively from current directory
sterion-extra inspector
# or shorter
sterion-extra i
# Open the inspector for a specific file
sterion-extra i <path_to_traj.json>
# Search for trajectory files in a specific directory
sterion-extra i <path_to_directory>
```

## Key bindings

- `q`: Quit the inspector
- `h`/`LEFT`: Previous step
- `l`/`RIGHT`: Next step
- `j`/`DOWN`: Scroll down
- `k`/`UP`: Scroll up
- `H`: Previous trajectory
- `L`: Next trajectory
- `e`: Open current step in [jless](https://jless.io/)

### FAQ

> How can I select/copy text on the screen?

Hold down the `Alt`/`Option` key and use the mouse to select the text.

## Implementation

The inspector is implemented with [textual](https://textual.textualize.io/).

??? note "Implementation"

    - [Read on GitHub](https://github.com/yashwanthanands/sterion-agent/blob/main/src/sterion_agent/run/utilities/inspector.py)

    ```python linenums="1"
    --8<-- "src/sterion_agent/run/utilities/inspector.py"
    ```

{% include-markdown "../_footer.md" %}