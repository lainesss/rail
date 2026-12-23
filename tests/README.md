# Tests

Run the commands from this folder.

Run the tests and report coverage:

```bash
  uv run --project .. pytest . --cov --cov-config=../pyproject.toml --cov-report=term-missing
```

Build the package, check its metadata, then check the installed command. Delete
`../dist` first if it holds an older build:

```bash
  uv build --directory ..
  uvx twine check ../dist/*
  uv run --project .. python ../scripts/check_cli.py
```
