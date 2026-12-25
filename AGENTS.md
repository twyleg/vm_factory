# Working on vm_factory

This is a standalone Python 3.11+ library and CLI for disposable Xubuntu VMs on Arch Linux using QEMU/KVM and libvirt. Ordinary tests must run without root, KVM, a running libvirt daemon or a real ISO download.

## Readability and Clean Code

Apply Robert C. Martin’s Clean Code principles pragmatically. Prefer code that a maintainer can understand on the first reading, even when it takes more lines.

- Use names that express intent in the vocabulary of the workflow. Distinguish VM identity, domain, disk, host export and guest mount.
- Give each function one clear responsibility. Keep the main workflow readable from top to bottom. Extract a helper when its name explains a meaningful step or decision.
- Prefer guard clauses and named conditions to deep nesting. Use a plain loop when a comprehension would combine filtering, transformation and side effects.
- Put independent assignments and state changes on separate lines. Reserve tuple unpacking for values that belong together.
- Keep decisions separate from side effects where practical. Make filesystem writes, subprocess launches and libvirt mutations easy to spot.
- Keep each business rule in one place. Allow similar code when it represents different rules that can change independently.
- Explain the reason for a constraint, workaround or unusual ordering in a comment. Remove comments that merely repeat the code.
- Leave touched code easier to understand. Keep unrelated refactoring out of the change. Avoid speculative abstractions and arbitrary function-length limits.

## Python conventions

- Use absolute imports rooted at `vm_factory` for internal modules. Separate standard library, third-party and application imports with blank lines.
- Add type hints to new or changed function signatures. Prefer domain types for stable data structures. Validate external input at the boundary.
- Catch specific exceptions where recovery or useful context is possible. Preserve the original cause when translating an exception. Make failures visible without exposing secrets.

## Architecture and behavior

- Use `simple_python_app.subcommand_application.SubcommandApplication` for CLI registration and dispatch. Keep handlers thin and use the public VM operations for CLI and Python callers. Keep prompts, display formatting and process exits in the CLI.
- Persist an independent identity per VM. Verify domain UUID and disk ownership before lifecycle mutations. Treat failed libvirt queries as failures. Explicit replacement and destruction require ownership checks even after confirmation.
- Keep locks and recovery state per VM. Persist ownership and share records before side effects so interrupted operations can be reconciled. Preserve recovery records until cleanup succeeds.
- Keep SSH credentials, password files and provisioning data private. Never include them in logs or routine output. Preserve argument boundaries over SSH.
- Provision a generic guest with SSH and QEMU guest agent. Bound readiness and installer waits. Report customization and setup failures. Host package installation must be explicit, and QEMU storage access must be narrowly scoped.
- Export selected host directories directly through virtiofs. Never delete host share data or unmount the original host directory. Check device ownership and guest mount identity before detaching.
- Preserve existing public API contracts and persisted state. Document intentional changes and migration.

## Verification

Read the relevant code and tests before editing. For bug fixes, reproduce the failure with a regression test when practical. Test observable behavior, including the failure path, using fake command runners and temporary files.

Use tox 4 as the shared test entry point for local development and CI. Keep supported Python environments and checks in `tox.ini`. Run these commands from the repository root.

```bash
tox -e pytest -- tests/test_provision.py  # Focused pytest run
tox -e py311                          # One Python version
tox -e cli                            # Installed wheel and CLI checks
tox                                   # Full matrix and packaging checks
```

The full matrix is `py311`, `py312`, `py313`, `py314`, `pytest`, `lint`, `type`, `cli` and `docs`. Use `tox -e pytest` for the current interpreter, `tox -e py311,cli` for a local subset and `--` to forward arguments to pytest. Tox tests the installed wheel using the `test` extra. Install tox as a development tool outside runtime dependencies.

Report any skipped or unavailable interpreters separately from passing environments. CI must run each configured matrix entry. For packaging, entry point or resource changes, verify the installed wheel outside the source tree.

Update the README when setup, configuration, API behavior or operating procedures change. Report what changed, which checks ran, failures and anything still unverified.
