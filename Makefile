.PHONY: test lint format format-check static_type_check setup-hooks clean all check

# Default target
all: black lint static_type_check test

# The gate CI runs: the same legs as `all`, except formatting is CHECKED and
# never written. `all` keeps its developer shape — it formats the tree — so a
# run here and a run there can never disagree about anything but the rewrite.
check: format-check lint static_type_check test

# Fail (without writing) if formatting is off.
format-check:
	@echo "Checking formatting..."
	poetry run black --check .

# Run tests with pytest
test:
	@echo "Running tests with coverage..."
	poetry run pytest -v tests/ --cov=. --cov-report=term-missing

# Run linting with flake8
lint:
	@echo "Running linter..."
	poetry run flake8 .

# Format code with black
black:
	@echo "Running formatter..."
	poetry run black .

# Run static type checking with mypy
static_type_check:
	@echo "Running static type checker..."
	poetry run mypy . --exclude 'snippets/'

# Setup pre-commit hooks
setup-hooks:
	@echo "Setting up git hooks..."
	git config core.hooksPath .githooks
	chmod +x .githooks/pre-commit

# Clean up cache directories
clean:
	@echo "Cleaning up..."
	rm -rf .pytest_cache
	rm -rf .mypy_cache
	rm -rf .coverage
	find . -type d -name __pycache__ -exec rm -rf {} +