# Contributing

Run the standard-library test suite before opening a change:

```sh
python3 -m unittest discover -s tests -v
python3 -m compileall src tests
```

Keep the package dependency-free for Python 3.9+, add behavior tests for behavior changes, and avoid platform-specific assumptions in reusable modules. Documentation and examples must remain generic and free of private paths, hosts, and credentials.
