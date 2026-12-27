# AGENTS.md

## Mission

`lvmgort` (imported as `gort`) is the high-level library for remote and robotic observing with the SDSS-V Local Volume Mapper (LVM) at Las Campanas Observatory. It has two main parts:

- The `gort` library, used interactively and from scripts, which wraps the actors that control the telescopes, guiders, AG cameras, spectrographs, enclosure, and power switches, and coordinates them to observe tiles and run recipes (startup, shutdown, calibrations, etc.)
- The Overwatcher, a [CLU](https://github.com/sdss/clu) AMQP actor that runs the observatory autonomously: it opens and closes the dome, takes calibrations, observes, monitors the weather, alerts, and the health of the actors, and tries to recover from errors.

`gort` is an `asyncio` application. It commands the telescopes and the dome, often without anybody watching, so correctness and safety matter more than convenience.

Keep changes small, correct, and consistent with the existing architecture. Prefer the least invasive fix that preserves the public API and the behaviour of the library, the actor, and the CLI.

## Project structure

- `src/gort/__init__.py` — Version and the global configuration (`config`), which can be overridden with the file in `$GORT_CONFIG_FILE`.
- `src/gort/__main__.py` — The `gort` command line interface (`click`), used to start the Overwatcher and to run recipes.
- `src/gort/gort.py` — `GortClient`, the AMQP client with the device sets, and `Gort`, which adds the high-level observing methods.
- `src/gort/remote.py` — Programmatic representation of the remote actors and their commands.
- `src/gort/devices/` — One module per type of device (`ag.py`, `enclosure.py`, `guider.py`, `nps.py`, `spec.py`, `telemetry.py`, `telescope.py`). `core.py` defines the base classes `GortDevice` and `GortDeviceSet`.
- `src/gort/observer.py` — `GortObserver`, which runs the stages of the observation of a tile (slew, acquire, expose, etc.)
- `src/gort/tile.py`, `src/gort/exposure.py` — Tiles and their coordinates, and spectrograph exposures.
- `src/gort/transforms.py`, `src/gort/pointing.py` — Coordinate transformations (fibres, IFU offsets, k-mirror) and pointing models.
- `src/gort/recipes/` — Recipes (`operations.py`, `calibrations.py`). Subclasses of `BaseRecipe` are registered automatically and must define `name` and `recipe()`. `test.py` is a recipe for testing, not a `pytest` file.
- `src/gort/tools.py` — Helpers, including access to the scheduler, the LVM API, the database, and Redis.
- `src/gort/enums.py`, `src/gort/exceptions.py` — Error codes, events, and guider status; and exceptions.
- `src/gort/overwatcher/` — The Overwatcher. `overwatcher.py` defines the main class and `core.py` the base classes for modules and tasks. Each module monitors or controls one aspect: `alerts.py`, `calibrations.py`, `ephemeris.py`, `events.py`, `health.py`, `observer.py`, `safety.py`, and `transparency.py`.
  - `actor/` — The actor (`actor.py`) and its commands (`commands.py`).
  - `helpers/` — Dome, actor health, notifications, and daily tasks.
  - `troubleshooter/` — Handles errors while observing with a list of recovery recipes.
- `src/gort/etc/` — Configuration file (`lvmgort.yml`), default calibration schedule (`calibrations.yaml`), and the JSON schema of the actor keywords (`actor_schema.json`).
- `tests/` — `pytest` tests, with the same structure as the package. They run the real code of `gort` against a simulated observatory.
  - `simulation.py` — The simulated actors (`SimulatedLVM`), LVM API and scheduler (`SimulatedAPI`), and time (`SimulatedLoop`, `Clock`). Waiting takes no real time. `services.py` simulates Redis, the database, and the events.
  - `conftest.py` — The fixtures that connect `gort` to the simulation and that block any access to the network. `overwatcher/conftest.py` defines the ones for the Overwatcher.
  - `markers.py` — `bug("reason")` marks a test that describes the correct behaviour but that fails due to a known bug. List them with `uv run pytest tests/ -rx`.
- `scripts/` — Standalone operational scripts (not part of the package).
- `typings/` — Minimal stubs for `astropy`. `ty` does not use them.
- `docs/sphinx/` — Sphinx documentation.
- `Dockerfile` — Image used to deploy the Overwatcher. It installs the versions in `uv.lock`.
- `pyproject.toml` — Package configuration, dependencies, and `ruff`, `ty`, and `pytest` settings. Dependencies are managed with `uv` (`uv.lock`).

## Working rules

- Preserve backwards compatibility of the public API, the configuration file, the names and options of the recipes, the actor commands and keywords, and the data stored in Redis and the database unless a task explicitly requires a breaking change. Observers, notebooks, scripts, and other services depend on them.
- New or modified actor keywords must be added to `src/gort/etc/actor_schema.json`.
- Never change the logic that moves the telescopes or the dome, or that decides whether it is safe to do so (alerts, safety and ephemeris checks, local mode, retries and timeouts of the dome, shutdown and troubleshooting) without calling it out explicitly.
- If something fails or the conditions are unknown, the system must end in a safe state, with the dome closed.
- Do not hardcode values that belong in the configuration file, such as actor names, timeouts, and thresholds.
- Do not block the event loop. Run blocking or CPU-heavy work in an executor.
- Do not run code that connects to the actors, the scheduler, the database, or Redis, or that sends notifications, unless explicitly asked. At the observatory it controls real hardware.
- Avoid unrelated refactors or broad cleanup in the same patch.
- Add or update tests for any bug fix or feature change that affects runtime behaviour. Tests must not require RabbitMQ, a database, Redis, or any hardware.
- New and changed code should aim for full test coverage. The current coverage is low, so this is not a blocking requirement, but it should not decrease.
- Keep tests fast and independent of each other. Mock long waits.
- When fixing a bug that has a test marked with `bug()`, remove the mark. The mark is strict, so the test fails if the bug is fixed and the mark remains. The other tests describe the current behaviour: if a change breaks one, decide whether the change in behaviour is intended, and call it out.
- The tests follow the same formatting, linting, and type checking rules as the package, locally and in CI. Do not exclude `tests/` from `ruff` or `ty`.
- Annotate the tests, including the fixtures and their use as arguments. This is less strict than for the code in `src/`, where annotations are expected: skip them if they do not make the test clearer or safer.
- Match the surrounding style and naming conventions of the file being edited.
- New Python files start with the same header as the existing files, followed by `from __future__ import annotations`.
- `gort` requires Python 3.12 or newer, and is tested up to Python 3.15.
- Add dependencies with `uv add` (or `uv add --group <group>`) and keep `uv.lock` in sync. Declare the packages that are imported directly. Do not upgrade unrelated packages in the lockfile, since those are the versions that are deployed.
- In actor commands, report to the user through the command (`command.info()`, `command.warning()`, `command.fail()`, etc.) In the library use `gort.log`, and in the Overwatcher `overwatcher.log` and `overwatcher.notify()`, which also sends notifications to Slack.
- Prefer to update the Sphinx documentation for usage and library changes. Use the `README.md` file for installation instructions and high-level descriptions.

### Git and GitHub workflow

- Do not commit or push anything without explicit permission.
- Unless explicitly asked, commit the changes directly to main, but do not commit and push in one action, since the user may change their mind and want to open a PR with the just committed changes.
- Try to follow the 72/80 rule for commit messages. It's OK to go a bit over 72 (but ideally no more than 80 characters) if necessary for clarity.
- Keep PR titles reasonably short (ideally no more than 60 characters but more if needed for clarity).
- Use the `gh` CLI for all GitHub interactions.
- When asked to work on an issue, assign it to the user, and create a branch prefixed with the type and issue number (for example `fix/42-short-description` or `feat/42-short-description`).
- Reference the issue number in commit messages, and include `Closes #42` (or `Fixes #42`) in the PR description so that GitHub links and closes the issue on merge.

### Maintaining the CHANGELOG.md file

- The second level header is the release version, in the format `## <version> - <release-date>` (for example `## 1.13.1 - September 15, 2026`). Possible subsections, in this order, are:
  - `### 💥 Breaking changes` for breaking changes.
  - `### 🚀 New` for new features.
  - `### ✨ Improved` for improvements on existing features.
  - `### 🔧 Fixed` for bug fixes.
  - `### ⚙️ Engineering` for behind-the-scenes changes that do not affect the user (packaging, linting, build system, etc.)
- Changes to the currently untagged version go under `## Next release`.
- Use `*` for the list items, as in the rest of the file.
- When opening a PR for a change, the change must be preceded by a link to the PR in the format `* [#<PR-number>](https://github.com/sdss/lvmgort/pull/<PR-number>): <text describing the change>`. Use full links, not bare `#<PR-number>` references. If a change comes from several PRs, link all of them, separated by commas.
- If a PR has multiple changes in the same subsection, list the PR once followed by a nested list with one sub-item per change.
- Keep the entries short, with items with PR numbers on top and ordered by PR.
- Always keep the Markdown files properly formatted and linted. Do not hard-wrap lines.

### Tagging

- When asked to tag, always confirm with the user if you do not receive a tag version or a semantic part to update (for example `Tag a new minor version`). The tag name should NOT be prefixed by a `v`. Update the version in `pyproject.toml` (and `uv.lock`), and update `CHANGELOG.md` by converting the `Next release` section to the released format. Commit as `Release <version>`.
- After tagging and pushing, bump the version to the next alpha release using PEP 440 format (e.g., from `1.13.1` bump to `1.13.2a1`) with a commit message `Bump version to <version>`. Do not add the `Next release` header in the `CHANGELOG` until the first change.
- Pushing a tag triggers the release workflow, which creates the GitHub release from `CHANGELOG.md` and publishes the package to PyPI, and the Docker workflow, which builds and pushes the image. Pushing to `main` updates the `latest` image.

## Validation commands

Install all the dependency groups with `uv sync --all-groups`. Then run the smallest relevant validation for the scope of the change. Typical commands:

- `uv run pytest tests/` (add `-n 4 --no-cov` to run them in parallel and without coverage, which is much faster)
- `uv run ruff check .`
- `uv run ruff format --check .`
- `uv run ty check`
- `uv run sphinx-build -b html docs/sphinx docs/sphinx/_build/html` (if the documentation changed)

If a `ty` diagnostic cannot be fixed, silence it on that line with `# ty: ignore[<rule>]` and a comment explaining why.

## Before finishing

- Verify the relevant checks pass before claiming completion.
- Summarise the verification commands and outcomes in the final response.
- Keep commit messages and PR summaries focused on the behaviour that changed.

## Communication expectations

- Be explicit about assumptions when something is ambiguous.
- Call out risk or edge cases when a fix changes observable behaviour, especially anything that affects the telescopes, the dome, or the autonomous operation of the Overwatcher.
- If a task is blocked by missing context, ask for the required information instead of guessing.
