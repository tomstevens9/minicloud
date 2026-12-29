.DEFAULT_GOAL := check
.PHONY: setup check quick static format-check lint types dead-code workflows test unit fuzz acceptance crash docs fix

UV := uv run --quiet
# How many tests run at once. 0 runs them one by one. Those with containers need the most memory.
WORKERS ?= 2
# How long `make crash` starts new cases.
SECONDS ?= 60

setup: ## Install dependencies and create or update uv.lock
	uv sync

check: static test ## Everything that must pass before work is done

quick: static ## For use while working: all static checks, and the unit tests that can run in parallel
	@$(UV) pytest -n $(WORKERS) -m "not alone" tests/unit

static: format-check lint types dead-code workflows ## Every check that isn't a test

format-check:
	@$(UV) ruff format --check --quiet . || { echo "Formatting: run 'make fix'"; exit 1; }

lint:
	@$(UV) ruff check --quiet .

types:
	@$(UV) mypy --no-error-summary src tests

dead-code:
	@$(UV) vulture

workflows: ## Security mistakes in GitHub Actions
	@$(UV) zizmor --offline --quiet .github

test:
	@$(UV) pytest -m alone
	@$(UV) pytest -n $(WORKERS) -m "not alone"

unit: ## Everything but the acceptance tests
	@$(UV) pytest -m alone tests/unit
	@$(UV) pytest -n $(WORKERS) -m "not alone" tests/unit

# How many examples each property-based test tries in `make fuzz`
FUZZ_EXAMPLES ?= 2000

fuzz: ## The property-based tests, with many more examples that are different each time
	@FUZZ_EXAMPLES=$(FUZZ_EXAMPLES) $(UV) pytest -n $(WORKERS) -m hypothesis --timeout=1200 tests/unit

acceptance: ## Only the tests with real clients
	@$(UV) pytest -m alone tests/acceptance
	@$(UV) pytest -n $(WORKERS) -m "not alone" tests/acceptance

crash: ## Kill servers at random points and look for lost data. OPTIONS: see tests/unit/crashing
	@PYTHONPATH=tests/unit:tests/acceptance $(UV) python -m crashing --seconds $(SECONDS) $(OPTIONS)

docs: ## Build the doc site in the directory site
	@uv run --quiet --locked --isolated --only-group docs mkdocs build --strict

fix: ## Apply formatting and safe lint fixes
	@$(UV) ruff format .
	@$(UV) ruff check --fix .
