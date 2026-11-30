# Publication safety — operator configuration

The `Publish` workflow (`.github/workflows/publish.yml`) has two jobs:

- `build_and_verify` has only `contents: read` and `actions: read`. It validates
  the dispatch authorization, exact tag and commit, default-branch ancestry,
  workflow identity and CI provenance, Python/package/plugin versions, frozen
  Bun dependencies, the Python and plugin gates, distribution contents, Twine,
  a clean-wheel install and a SHA-256 manifest. It runs all build and test code.
- `publish` has `contents: read` plus `id-token: write`, depends on the
  successful build job, downloads only that job's artifact from **this workflow
  run**, verifies its hashes, moves the manifest out of `dist`, and invokes the
  pinned PyPA action with only the wheel and sdist in `packages-dir: dist`. It
  does not check out source, install dependencies, run Python/Bun or execute
  repository code.

This follows PyPI's Trusted Publishing guidance: per-job permissions, a dedicated
protected environment, and a publishing job limited to retrieving validated
distributions and publishing them.

References:

- <https://docs.pypi.org/trusted-publishers/security-model/>
- <https://docs.pypi.org/trusted-publishers/using-a-publisher/>

## CI provenance check

Display names are not proof. The build job:

1. resolves `.github/workflows/ci.yml` through the workflow-specific Actions API
   and requires the returned `path` to be that exact file;
2. queries that workflow's successful `push` runs for the exact requested
   `head_sha`, rejects pagination and foreign repositories, and selects one
   completed successful run;
3. queries the jobs of that selected run, and requires each observed job to have
   the same `run_id` and `head_sha`;
4. requires all ten mandatory CI jobs (`test (3.11)`, `test (3.12)`,
   `test (3.13)`, `test (3.14)`, `platform (macos-latest)`,
   `platform (windows-latest)`, `plugin`, `package`, `audit`, `smoke`) to be
   completed and successful.

A same-named workflow, a successful job for a different commit, or a job name
observed outside the selected canonical run cannot authorize publication.

## Repository controls required outside the workflow

Writing `environment: pypi` in YAML only creates an unprotected environment.
A repository admin must configure all of the following in GitHub settings:

1. **Environment** `pypi` with **Required reviewers** (maintainers who may
   approve a release) and **Allow administrators to bypass configured
   protection rules** disabled. A wait timer is recommended. This environment
   approval is the explicit maintainer gate for the privileged `publish` job.

   Tamias currently operates under a **single-maintainer release policy**:
   approval remains mandatory, but **prevent self-review** is disabled because
   there is no second maintainer to review independently. This is an explicit,
   documented limitation of a one-maintainer project, not a bypass of the
   workflow's technical checks. Once a second active maintainer exists, enable
   `prevent self-review` so the gate requires an independent approver.
2. **Deployment branches and tags** for the environment restricted to the
   default branch (`master`), because `workflow_dispatch` runs from the default
   branch even when the build checks out the release commit.
3. **Branch protection** on the default branch requiring a pull request and the
   CI checks, so the workflow used to authorize publication cannot be changed
   unreviewed. Under the single-maintainer policy there is no second approver,
   so the required approving-review count is zero; the mandatory human gate is
   the `pypi` environment approval. Consider a `CODEOWNERS` rule for
   `.github/workflows/`.
4. **Tag protection** for `v*`, so only maintainers can create or move the
   release tag that the workflow verifies.
5. **Required status checks** on the default branch for every mandatory CI job
   listed above.
6. **PyPI Trusted Publisher** registered for this repository with:
   - owner: `kr1shnac`
   - repository: `tamias`
   - workflow: `publish.yml`
   - environment: `pypi`
   - PyPI project: `tamias`

   This registration is unchanged by this release. Do not create or store a
   PyPI API token in the repository or environment secrets. Only the `publish`
   job requests `id-token: write`.

## Maintainer release invocation

After the reviewed commit is on the default branch, the canonical `ci.yml`
workflow has a completed successful `push` run for that exact commit with every
mandatory gate green, and a `vMAJOR.MINOR.PATCH` tag points to that commit,
dispatch `Publish` explicitly from the default branch with:

- `tag`: exact tag, for example `v2.0.0`
- `sha`: exact lowercase 40-character commit SHA that the tag points to

The workflow fails closed if the dispatch ref is not the default branch, the tag
or SHA is not exact, `HEAD` differs from the SHA, the tag resolves to a different
commit, the commit is not in default-branch history, either workflow file in the
tag differs from the default-branch version, canonical CI provenance is missing
or unsuccessful, a required job is missing or unsuccessful, the package/plugin
versions disagree, any gate fails, a wheel-install smoke check fails, or the
distributions do not carry the accepted `bun.lock` byte-for-byte. The privileged
job independently verifies the artifact's SHA-256 manifest immediately before
publication, then relocates the manifest so PyPI receives only the wheel and
sdist.

## What is deliberately absent

- No `workflow_run`, `push`, tag-push, release or schedule trigger.
- No repository code, pip install or Bun in the privileged publish job.
- No artifact from another workflow run: `download-artifact` is called with no
  `run-id` or `github-token`, so it defaults to the current workflow run.
- No manifest in the PyPI payload: `SHA256SUMS.txt` is verified and then moved
  out of `dist`.
- No repository secret referenced by the publication workflow.
- No automatic GitHub Release step: create releases explicitly after verifying
  the published distributions.

Remote CI and actual publication remain outside local verification. For `2.0.0`
they were verified separately after the local gate: canonical CI passed for the
approved head, and [publication run 46425954969](https://github.com/kr1shnac/tamias/actions/runs/46425954969)
published the validated artifacts to [PyPI](https://pypi.org/project/tamias/2.0.0/)
with Trusted Publishing and verifiable attestations. That evidence is external to
the local checks described here and does not extend their claims.
