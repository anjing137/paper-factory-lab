# Contributing to Paper Factory Lab

Contributions are welcome! Please follow these guidelines:

1. **Keep the core deterministic and dependency-light**: avoid heavy runtime dependencies and never hardcode machine-specific paths, hostnames, or credentials.
2. **Never commit private research data, API keys, or unpublished manuscripts**. Use synthetic fixtures in `examples/` and `tests/`.
3. **Run the full test suite before opening a PR**:
   ```bash
   PYTHONPATH=src:tests python3 -B -m unittest discover -s tests -v
   PYTHONPATH=src python3 -B tests/eval_suite.py
   ```
