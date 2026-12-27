IMAGE ?= mysql:8.4.13
SEED ?= 0

ifneq ($(shell docker version --format '{{.Server.Os}}' 2> /dev/null),linux)
COVERAGE := 45
endif

.PHONY: prove bench

prove:
	uv run python -m tests.prove --image $(IMAGE) --seed $(SEED)

bench:
	uv run python -m tests.bench
