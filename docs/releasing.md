# Releasing

How to give a version of Mini cloud a number and publish it. This is for the maintainer. To install a release, see [Upgrading](operations.md#upgrading).

## Version numbers

The version in `pyproject.toml` is the only one that is written by hand. `uv.lock` has a copy, and the server, the tag and the release on GitHub all take it from there. `main` keeps the number of the last release until the next one. On a machine that follows `main`, `git -C /opt/minicloud describe --tags` says how far it is past that.

Numbers are `MAJOR.MINOR.PATCH`, as in [Semantic Versioning](https://semver.org/):

| Change | Before 1.0.0 | From 1.0.0 |
|---|---|---|
| Breaking: someone has to change something, or loses something | MINOR | MAJOR |
| The data has a new format, or there is a new feature | MINOR | MINOR |
| Only fixes, with the same format of the data | PATCH | PATCH |

These are breaking:

- **API:** a supported operation, parameter or value is removed, or does something else. Fixing a difference from AWS is breaking only if programs that work today would stop working.
- **Settings and command line:** an option, variable or command is removed, renamed, or gets a default that behaves differently.
- **Installation:** an upgrade needs a step that `deploy/upgrade.sh` doesn't do, or newer versions of systemd, Podman or Python.
- **Data:** older data or backups can no longer be upgraded or restored.

These are not: the text of errors and logs, the console's pages, and the Python modules, which only the server itself uses.

**A new format of the data is not breaking, because the server upgrades it by itself. But it is never in a PATCH release,** because older servers can't use the data afterwards. So changing between releases that differ only in PATCH never needs a backup to be restored, in either direction.

The format is what the `schema.py` of each component says, and `deploy/upgrade.sh` compares those files. So anything that an older server must not touch needs a new step there, even if no table changes.

## The changelog

Add what people will notice to "Unreleased" in [CHANGELOG.md](../CHANGELOG.md), in the pull request that changes it. Leave out tests and refactoring. Start with what they have to do, if anything, and say if the format of the data changes.

Write each paragraph and list item on one line, because GitHub shows line breaks in releases.

## Making a release

1. See whether the format of the data has changed since the last release, such as v0.1.0. If this prints anything, it isn't a PATCH release:

    ```bash
    git diff --stat v0.1.0 origin/main -- 'src/minicloud/*/schema.py'
    ```

2. On a new branch, set the version. This changes `pyproject.toml` and `uv.lock`:

    ```bash
    uv version 0.2.0
    ```

3. In `CHANGELOG.md`, change "Unreleased" to the version and the date, such as `## 0.2.0 (2027-01-31)`. This prints what the release will say, or what is wrong:

    ```bash
    python3 .github/release_notes.py v0.2.0
    ```

4. Merge that as a pull request, and wait until "Check" has passed on `main` for the merge commit. If something else is merged before it finishes, GitHub cancels it, and you have to run it again.

5. Tag that commit, and push the tag:

    ```bash
    git fetch
    git tag v0.2.0 THE_MERGE_COMMIT
    git push origin v0.2.0
    ```

The workflow "Release" then checks that the commit is on `main`, that "Check" passed there, and that the version and the changelog match the tag. If so, it publishes the release.

If it fails because "Check" hasn't passed, run it again once it has. If the tag is wrong, delete it with `git push --delete origin v0.2.0` and `git tag --delete v0.2.0`, and start again. **Never move or reuse the tag of a release that has been published,** because installations may have it already. Release a new PATCH instead.

## Changing how upgrades work

[`deploy/upgrade.sh`](../deploy/upgrade.sh) of the version that is installed only chooses the new version and gets its files. Then it runs [`deploy/switch-release.sh`](../deploy/switch-release.sh) of the new version, so changes there apply to the release that has them. Every older version runs it with the same arguments, so don't change what those mean.

When going back, both are those of the newer version. Test changes with `tests/unit/test_switch_release.py`, which ends an upgrade at every step.
