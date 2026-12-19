# Contributing to Trimlight Edge

Thanks for helping improve this integration! Here's how to get set up.

## Development Environment

**Requirements:** Python 3.12+

```bash
git clone https://github.com/Michael-Civitillo/trimlight-edge-ha
cd trimlight-edge-ha
python -m venv venv
source venv/bin/activate   # Windows: venv\Scripts\activate
pip install -r requirements_test.txt
```

`requirements_test.txt` is the oldest Home Assistant the tests run on (2024.12) and installs on Python 3.12 and 3.13. On Python 3.14, or to test against a current Home Assistant (2026.10), install `requirements_test_current.txt` instead. CI runs the tests on both.

## Running Tests

```bash
pytest tests/ -v
```

With coverage:
```bash
pytest tests/ --cov=custom_components/trimlight_edge --cov-report=term-missing
```

## Making Changes

1. Fork the repo and create a branch: `git checkout -b feat/my-feature`
2. Make your changes
3. Run tests and ensure they pass
4. Bump the `version` in `custom_components/trimlight_edge/manifest.json` if it's a user-facing change
5. Add an entry to `CHANGELOG.md`
6. Open a pull request — fill out the PR template

## Reporting Bugs

Use the [bug report template](.github/ISSUE_TEMPLATE/bug_report.yml). Include:
- Your HA version
- Integration version
- Relevant logs (enable debug logging: add `custom_components.trimlight_edge: debug` under `logger > logs` in `configuration.yaml`, or use **Enable debug logging** on the integration's page)

## Requesting Features

Use the [feature request template](.github/ISSUE_TEMPLATE/feature_request.yml).

## Sharing a Pattern

The easiest way is from the card: open the pattern, tap **Share**, then **Add it to the gallery**. GitHub opens the [share a pattern form](.github/ISSUE_TEMPLATE/share_pattern.yml) with the pattern code filled in. A check runs on the issue and comments to say whether the pattern can go in, or what to fix.

Gallery patterns live in [`patterns/`](patterns/README.md), one JSON file each. `index.json`, `README.md` and `previews/` are made from those files by `python scripts/gallery.py build`, and the tests fail if they're out of date.

**For maintainers:** when a shared pattern's check has passed, label its issue `add-to-gallery`. The gallery workflow commits the pattern to `main` and closes the issue. If it can't, it says why in its comment and takes the label off.

## Code Style

- Follow existing patterns in the codebase
- Keep functions small and focused
- Type-hint all function signatures
