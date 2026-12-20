# APatch Core

**Give a coding agent a task with a scope and a test you can inspect.** APatch connects a specific requirement to the files an agent may change, the checks it must run and the evidence it produces.

[Install 0.8.58](https://pypi.org/project/apatch/0.8.58/) · [Release notes](https://github.com/petro1eum/apatch-oss/releases/tag/v0.8.58) · [Runtime manual](https://github.com/petro1eum/apatch-oss/blob/main/README.md) · [Documentation index](https://github.com/petro1eum/apatch-oss/blob/main/docs/README.md) · [По-русски](https://github.com/petro1eum/apatch-oss/blob/main/docs/core-quickstart-ru.md)

## Choose your starting point

| I want to… | Start here |
| --- | --- |
| Review a plan, run an agent and inspect the result in a browser | [APatch Studio OSS](https://github.com/petro1eum/apatch-studio-oss) includes Core as a dependency |
| Integrate my editor or use a command line | Install Core below and follow the [MCP guide](https://github.com/petro1eum/apatch-oss/blob/main/docs/mcp_setup.md) |
| Sign a tool result or verify a portable receipt in Python | Use the [TrustChain library](https://github.com/petro1eum/trust_chain) directly |
| Receive a CoWork assignment or submit files | Follow the [Studio handoff guide](https://github.com/petro1eum/apatch-studio-oss/blob/main/docs/GETTING-STARTED.md#delivering-files-to-a-customer) |

## Try the CLI

Use Python 3.10+ on macOS or Linux. Run these commands from a disposable Git checkout you trust. Keeping the environment outside the checkout makes changes easier to review.

```bash
python3 -m venv ~/.venvs/apatch-core
source ~/.venvs/apatch-core/bin/activate
python -m pip install "apatch[mcp]==0.8.58"
python -m pip check
apatch --version
apatch doctor --target-dir . --json
apatch spec list --target-dir .
```

Expect `apatch, version 0.8.58`. TrustChain is a base dependency. The `mcp` extra adds the editor integration. For a CLI-only installation use `python -m pip install "apatch==0.8.58"`.

Read `python_executable`, `workspace`, `enforcement` and `mcp_health` in the diagnostic output. A new checkout may have no specifications or configured MCP process. The editor must also expose the tools in its active session. Keep the report private because it can contain local paths and configuration.

## From a request to a checkable result

Suppose a CSV exporter drops the last row when a file has no final newline.

1. **Define the outcome.** A two-row input must produce both rows in order, with or without a trailing newline. Capture both cases in tests.
2. **Agree on scope.** Allow changes to the exporter. Keep the test fixtures and expected output under reviewer control. Review the [workspace settings](https://github.com/petro1eum/apatch-oss/blob/main/docs/getting-started.md) before enabling enforcement.
3. **Inspect the plan.** Map the requirement to the exact verification command. Check the revision, allowed writes and test ownership. Use the ID reported by `apatch spec list`.
4. **Review the run.** Compare the diff, the executed checks and their recorded results against that same requirement. A changed test or a wider scope calls for a new review.

To preview this example in a fresh scratch repository, create `docs/specs/SPEC-EXPORT-1.md` with the following content.

```markdown
# SPEC-EXPORT-1 CSV export

## R1 Keep the last row (verify: python -m unittest discover -s tests -p test_export.py)
Export both input rows in order with and without a final newline.
Only exporter.py may change. The reviewer owns tests/test_export.py.
```

```bash
apatch spec list --target-dir .
apatch spec lint --spec SPEC-EXPORT-1
apatch spec run --spec SPEC-EXPORT-1 --dry-run
```

Expect `PASS SPEC-EXPORT-1` and a discovery step for `R1`. A dry run may create local metadata in `.apatch/`. It leaves the implementation alone and supplies no evidence of a passing test. Before an actual run you need the exporter, the reviewer-owned test and an enforced write scope. A sentence about scope in a Markdown file cannot enforce it by itself.

If a real plan stops at an unattested prerequisite, check the upstream requirement and its evidence first. To exercise a real task, follow [executable specifications](https://github.com/petro1eum/apatch-oss/blob/main/docs/executable-specs.md) and [SPEC authoring](https://github.com/petro1eum/apatch-oss/blob/main/docs/spec-authoring.md).

**Control depends on configuration.** Audit mode records activity. Strict controls apply to operations routed through the configured runtime. Review [the runtime invariants](https://github.com/petro1eum/apatch-oss/blob/main/docs/governed-runtime-invariants.md) before relying on enforcement. Owner acceptance remains a separate decision.

## Evidence and delivery

Core uses TrustChain to sign evidence. A reviewer still needs the expected signer, the exact task, the checks and the result. A file digest lets the recipient compare bytes. To inspect the work, the customer also needs the agreed files.

[Connect a project](https://github.com/petro1eum/apatch-oss/blob/main/docs/governed-work-trustchain.md) · [Review the delivery contract](https://github.com/petro1eum/apatch-oss/blob/main/docs/specs/SPEC-COWORK-SELECTIVE-DELIVERY-1.md) · [Check a release](https://github.com/petro1eum/apatch-oss/blob/main/docs/oss-verification.md) · [MIT license](https://github.com/petro1eum/apatch-oss/blob/main/LICENSE)

The GitHub guide tracks the published CLI. The [package README at v0.8.58](https://github.com/petro1eum/apatch-oss/blob/v0.8.58/README.md) and its source inventory describe the release as built.
