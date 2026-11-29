# Local guardrail against shortcuts/accidents.
# True anti-tampering boundary = Sandbox + Protected CI (outside agent write access).

BASE_BRANCH ?= main
LOCK_TAG ?= lock-slice
MAX_DIFF_LINES ?= 250
LOCKED_PATHS ?= tests/ core/schemas.py Makefile
CRITICAL ?= core/
DEP_FILES ?= requirements.txt pyproject.toml
EXCL = ':(exclude)*.lock'
HAVE_LOCK = git rev-parse -q --verify "$(LOCK_TAG)^{commit}" >/dev/null 2>&1

.PHONY: lock check close reset-dry reset

# Stage ONLY intended contract/test files first (git add <paths>), verify Red Phase, then:
lock:
	@test -n "$(MSG)" || { echo "Usage: make lock MSG='lock: feature'"; exit 1; }
	git status -s
	git commit -m "$(MSG)"
	git tag -f $(LOCK_TAG)

check:
	@if ! $(HAVE_LOCK); then \
		if [ -n "$$(git status --porcelain -- $(CRITICAL))" ] || \
			(git rev-parse -q --verify $(BASE_BRANCH) >/dev/null 2>&1 && ! git diff --exit-code $(BASE_BRANCH)...HEAD -- $(CRITICAL) >/dev/null); then \
			echo "FAIL: critical path touched without lock (use Vault gear)"; exit 1; \
		fi; \
	else \
		git diff --exit-code $(LOCK_TAG) -- $(LOCKED_PATHS) >/dev/null || { echo "FAIL: locked files modified"; exit 1; }; \
		test -z "$$(git ls-files --others --exclude-standard -- $(LOCKED_PATHS))" || { echo "FAIL: untracked file in locked path"; exit 1; }; \
		if [ "$(ALLOW_DEP_CHANGE)" != "1" ]; then \
			git diff --exit-code $(LOCK_TAG) -- $(DEP_FILES) >/dev/null || { echo "FAIL: deps modified"; exit 1; }; \
			test -z "$$(git ls-files --others --exclude-standard -- $(DEP_FILES))" || { echo "FAIL: new untracked dep file"; exit 1; }; \
		fi; \
		TRACKED=$$(git diff --numstat $(LOCK_TAG) -- . $(EXCL) | awk '{s+=$$1+$$2} END {print s+0}'); \
		NEW=$$(git ls-files --others --exclude-standard -- . $(EXCL) | while IFS= read -r f; do \
			[ -f "$$f" ] && grep -Iq . "$$f" 2>/dev/null && awk 'END{print NR}' "$$f"; \
		done | awk '{s+=$$1} END {print s+0}'); \
		TOTAL=$$(( $${TRACKED:-0} + $${NEW:-0} )); \
		echo "Changed lines: $$TOTAL / $(MAX_DIFF_LINES)"; \
		test $$TOTAL -le $(MAX_DIFF_LINES) || { echo "FAIL: diff too large — split slice"; exit 1; }; \
	fi
	gitleaks dir . --no-banner --redact
	gitleaks git . --no-banner --redact
	ruff check .
	mypy .
	pytest -q

# Stage intended files first (git add <paths>), then commit & clean lock tag:
close:
	@test -n "$(MSG)" || { echo "Usage: make close MSG='feat: slice'"; exit 1; }
	git status -s
	git commit -m "$(MSG)"
	@git tag -d $(LOCK_TAG) >/dev/null 2>&1 || true

reset-dry:
	@$(HAVE_LOCK) || { echo "No $(LOCK_TAG) tag found."; exit 1; }
	git status --short
	git clean -nd

reset:
	@$(HAVE_LOCK) || { echo "No $(LOCK_TAG) tag found. Aborting."; exit 1; }
	git reset --hard $(LOCK_TAG)
	git clean -fd
