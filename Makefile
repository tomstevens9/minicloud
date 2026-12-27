.DEFAULT_GOAL := check
.PHONY: setup check format-check lint types dead-code workflows test unit acceptance docs fix

UV := uv run --quiet

setup: ## Install dependencies and create or update uv.lock
	uv sync

check: format-check lint types dead-code workflows test ## Everything that must pass before work is done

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
	@$(UV) pytest

unit: ## Everything but the acceptance tests
	@$(UV) pytest tests/unit

acceptance: ## Only the tests with real clients
	@$(UV) pytest tests/acceptance

docs: ## Build the doc site in the directory site
	@uv run --quiet --locked --isolated --only-group docs mkdocs build --strict

fix: ## Apply formatting and safe lint fixes
	@$(UV) ruff format .
	@$(UV) ruff check --fix .
