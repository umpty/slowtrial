# Contributing

This project follows the [umpty handbook](https://github.com/umpty/handbook). Read `process.md` there before the first change.

```sh
make check
```

runs the lint, tests and audit of CI. `make fmt` formats. A change is ready when `make check` passes.

## Requirements

- [uv](https://docs.astral.sh/uv/) 0.14 or newer
- make and jq
- `make setup` installs the rest
- Docker with Linux containers, for the tests with a server

## Tests

Most of this program only does something next to a database server. Where Docker has no Linux containers, as on the workers with macOS and Windows, the tests with a server are skipped and `project.mk` asks for 45 percent coverage instead of 90. On Linux in CI they cannot be skipped.

`SLOWTRIAL_IMAGES="mysql:8.0.46 mariadb:10.6.28" make test` runs them on other versions.

```sh
make prove IMAGE=mariadb:11.8.10 SEED=7
```

makes thousands of queries by chance and compares each rewrite with the answer of the server. It then carries out what is recommended and counts the rows with the server's own numbers. CI does that for each version that the README names. `make bench` measures the budgets in `docs/brief.md`.

## Parts

- `lexer.py` splits SQL. Everything that hides values or refuses a statement stands on it, and not on `sqlglot`, which reads some texts in another way than the server.
- `rows.py` uses inner parts of PyMySQL, because its own way of reading rows takes more time than the server needs. That is why `pyproject.toml` holds PyMySQL to one minor version.
