<!-- Thanks for contributing. CONTRIBUTING.md has the full rules; this is the short form. -->

## What changes

<!-- One change per pull request. What does it do, in a sentence or two? -->

## Why

<!-- The problem it solves. Link the issue: "Fixes #123". -->

## How it was tested

<!-- Commands you ran and what you checked by hand. New behaviour comes with tests. -->

- [ ] `scripts/ci.sh` passes (CI runs it on Python 3.11, 3.12 and 3.13)

## Checklist

- [ ] Title is a conventional commit (`feat:`, `fix:`, `docs:`, `chore:`, `refactor:`, `test:`)
- [ ] No secrets, and no real host names, addresses, user names or site names, in code,
      tests, docs or this description (use `*.example` and `192.0.2.0/24`)
- [ ] Loom still starts when a backend is down; new network calls have a timeout
- [ ] Authorization still fails closed (keys, scoped keys, Cloudflare Access)
- [ ] If this touches the SSH connector: tests for the bypass it might open, not only
      for the feature
- [ ] README updated if configuration or behaviour changed
- [ ] `CHANGELOG.md` has a line under **Unreleased** if users will notice the change
