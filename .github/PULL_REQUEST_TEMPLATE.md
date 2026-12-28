<!-- Describe the change and link any related issue or runbook -->
## Summary
* What changed and why?

<!-- Complete every check below before merging into main -->
## Verification & Rollback Checklist
* [ ] `alembic check` and `pytest tests/program_test.py -v` pass
* [ ] `pip-audit` and `bandit -r src/` report zero issues
* [ ] **Rollback Plan:** Run `bash runbooks/rollback.sh` (`alembic downgrade -1`) and `git revert <merge-commit>`
