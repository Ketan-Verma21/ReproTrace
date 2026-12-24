# Releasing ReproTrace

Releases go to PyPI from GitHub Actions with Trusted Publishing: PyPI trusts this
repository's `release.yml` workflow directly, so no PyPI password or API token is stored in
GitHub or anywhere else.

## One-time setup

1. **Accounts.** Create accounts on [pypi.org](https://pypi.org) and
   [test.pypi.org](https://test.pypi.org) (they are separate) and turn on two-factor
   authentication on both.
2. **Pending publishers.** On each site, open *Your account > Publishing > Add a new pending
   publisher > GitHub* and enter:

   | Field | PyPI | TestPyPI |
   |---|---|---|
   | PyPI project name | `reprotrace` | `reprotrace` |
   | Owner | `Ketan-Verma21` | `Ketan-Verma21` |
   | Repository name | `ReproTrace` | `ReproTrace` |
   | Workflow name | `release.yml` | `release.yml` |
   | Environment name | `pypi` | `testpypi` |

   A pending publisher reserves the name; the project is created by the first upload.
3. **GitHub environments.** In the repository, *Settings > Environments*, create `pypi` and
   `testpypi`. For `pypi`, add yourself under *Required reviewers*, so every real upload
   waits for your approval.

## Protecting main

`main` is what gets released, so nothing reaches it untested. The ruleset in
`docs/ruleset-main.json` makes GitHub enforce three things for everyone, admins included:

- changes reach `main` only through a pull request, never by a direct push;
- a pull request can be merged only when the `ci passed` check is green (lint, the test
  suite on Python 3.11 and 3.12, and the capture example), and only if the branch is up to
  date with `main`, so what was tested is what gets merged;
- `main` cannot be force-pushed or deleted.

No review approval is required (one maintainer); add one in the ruleset if others join.
Apply it once (needs the GitHub CLI, logged in as the repository owner):

```text
gh api repos/Ketan-Verma21/ReproTrace/rulesets --method POST --input docs/ruleset-main.json
```

It then appears under *Settings > Rules > Rulesets*, where it can be changed or switched off.
The `ci passed` check must have run at least once (any push to `main` or pull request) before
GitHub offers it in the settings page; the command above does not need that.

The release workflow adds two more guards: it publishes only a commit that is on `main`, and
it runs the whole CI again on that commit before building.

## Trial run on TestPyPI

*Actions > release > Run workflow* builds the package, checks it (`twine check`, a clean
install, `reprotrace version`) and uploads it to TestPyPI. Try the result:

```text
pipx install --index-url https://test.pypi.org/simple/ \
  --pip-args="--extra-index-url https://pypi.org/simple/" reprotrace
reprotrace version
```

The extra index is needed because the dependencies (Typer, Pydantic) live on the real PyPI.
TestPyPI accepts each version once; rerunning the trial skips files that already exist.

## Each release

1. On a branch, set the new version in `pyproject.toml` and `src/reprotrace/__init__.py`,
   and add a section to `CHANGELOG.md`. Run `pytest && ruff check .`.
2. Push the branch and open a pull request; merge it when `ci passed` is green:

   ```text
   git switch -c release-0.2.0
   git commit -am "Release 0.2.0"
   git push -u origin release-0.2.0
   gh pr create --fill
   gh pr merge --squash --delete-branch   # after ci passed is green
   ```

3. Tag the merged commit on `main` and create the GitHub release (the tag must be `v` plus
   the version, or the workflow stops before uploading; the example is for 0.2.0):

   ```text
   git switch main && git pull
   awk '/^## v0.2.0/{f=1;next} /^## /{f=0} f' CHANGELOG.md > /tmp/notes.md
   git tag -a v0.2.0 -m "ReproTrace v0.2.0"
   git push origin v0.2.0
   gh release create v0.2.0 --title "ReproTrace v0.2.0" --notes-file /tmp/notes.md
   ```

4. Publishing the release starts `release.yml`: CI again, build, checks, then the `pypi`
   deployment, which waits for your approval. A minute later `pipx install reprotrace`
   installs the new version.

A version number can never be uploaded to PyPI twice, even after deleting it. If something
is wrong with a release, fix it and release the next patch version.
