# Feature graph

Stored in `<data dir>/graph/`. It updates after screen observations, navigation, exploration, finished runs, ingested test results and dependency mapping. Asking for a feature (`get_feature_path`) writes that feature's own JSON, Markdown and Mermaid files under `graph/features/`.

## Your own names: `features.yaml`

Put it in the data dir (`<project>/.qa-mcp/features.yaml`) and commit it. It overrides guessed names.

```yaml
modules:
  apply.html: Loans            # guessed module name -> your name
features:
  - name: Apply for loan
    module: Loans
    description: Customer applies for a loan
    pages: ["/apply*"]         # URL paths; * is a wildcard
    tests: ["tests/test_loan.py::*"]
```

A declared feature replaces the per-page feature of the pages it covers. Removing the entry marks it `stale`. An unreadable file is refused; a feature matching no observed page is reported in `warnings`.

## Tests on a feature

| Link | Where it comes from |
|------|---------------------|
| declared | `tests:` patterns in `features.yaml` |
| inferred from page object | `map_test_dependencies`: test file → page object → screen |

Results come from `ingest_test_results`. `build_feature_graph` returns `coverage`: features with nothing run (`untested`) and with a failure (`failing`). An inferred link means the test uses that page's object, not that it checks the feature.

## Components

Each feature lists its own fields and buttons grouped by form, then tables, dialogs, messages, and "Results" (messages on a page reached by a recorded click on one of its buttons). Header, menu, footer and repeated navigation items are defined once as shared components.
