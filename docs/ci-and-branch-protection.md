# Continuous checks and branch protection

What runs on every pull request, and how the main branch is protected. Items marked done have run; the rest are still to do.

## Backend

- [x] **Unit tests (`check`)**: `.github/workflows/ci.yml` installs `requirements.txt` and runs `python -m unittest discover -s tests` on Linux. No secrets are set, and no model, network or real database is used: tests run against a throwaway SQLite file and replace every model call. One test (the PDF memory test) is skipped on macOS and runs on Linux.
- [ ] **Secret scanning in CI**: a separate `secrets` job (gitleaks or trufflehog) over the pull request's commits.
- [ ] **GitHub secret scanning and push protection**: a repository setting (Security), not a file.
- [ ] **Ruleset on `main`**: set to Active, require `check` and `secrets`, leave the bypass list empty, and tick "up to date". Add each required check only after it has run once on a pull request, or it can never pass.
- [ ] **Say it in the README**: which checks are required and why.

Run the tests locally with `make test`. The same command as CI is `python -m unittest discover -s tests`.
