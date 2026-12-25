# Maintainers

| Name | GitHub | Email | Area |
|---|---|---|---|
| Ride7Thus | [@Ride7Thus](https://github.com/Ride7Thus) | dred924@gmail.com | everything: agent, vdsm hook, packaging, releases |

## Contributing

- Bugs and feature requests: [GitHub issues](https://github.com/Ride7Thus/ovirt-ovn-metadata-agent/issues).
- Changes: pull requests against `main` from a `feature/...` or `fix/...`
  branch; CI must pass: `tox` (flake8, pylint, black, unit tests), the unit
  tests on el8, el9 and el10 with the libraries of their repositories, the
  functional tests (`tests/functional/run.sh`) and the RPM build
  (`automation/build-rpm.sh install`).

## Releases

- Fixes and minor changes raise the patch version (`0.1.0` -> `0.1.1`), new
  functionality the minor version (`0.1.x` -> `0.2.0`).
- Release steps:
  1. Set `__version__` in `ovirt_ovn_metadata_agent/__init__.py` and add a
     `%changelog` entry to `ovirt-ovn-metadata-agent.spec.in`.
  2. Tag the commit `v<version>`; a rebuild of the same version with
     packaging fixes only is tagged `v<version>-<release>` (release 2, 3...).
  3. The `build` workflow builds the RPMs and creates a draft GitHub release
     with the el8, el9 and el10 RPMs, the source RPM and the tarball. The
     tag must match `__version__`, otherwise the build fails.
  4. Write the release notes in English with the sections New, Changes,
     Packages and Upgrade, then publish the release.
