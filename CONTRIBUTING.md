# Contributing

Python 3.10+ with its standard SQLite module is enough to run the test suite.

```sh
python -m pip install -e .
python -m unittest discover -s tests -v
```

For a bug, include the SQLite version, workload configuration, command, and a small synthetic database generator. Do not upload production databases. Timing assertions must not depend on absolute milliseconds; test result equality, execution constraints and index isolation instead.

Changes to benchmark methodology should describe why the measurements are more meaningful and what limitations remain. Open an issue before adding another database engine.
