<img src=".github/logo.svg" width="72" height="72" alt="">

# slowtrial

Explains why a MySQL or MariaDB query is slow and proves on a copy whether an index helps.

Not released yet.

## Install and update

```sh
uv tool install git+https://github.com/umpty/slowtrial@release
uv tool upgrade slowtrial
```

As a library: `uv add git+https://github.com/umpty/slowtrial --branch release`, and `uv lock --upgrade-package slowtrial` to update.

## Usage

```sh
slowtrial world
```

```python
from slowtrial import greet

greet("world")
```

## Development

```sh
make check
```

See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

[MIT](LICENSE)
