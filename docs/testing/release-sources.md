# Public source revisions and manual tests

Copyright (C) 2026 Paul R. Decker. SPDX-License-Identifier: GPL-3.0-or-later.

Use this compatible source set when reproducing the 2G ALE and M110 release.
All revisions are public Git commits. A repository's main branch can advance;
select the listed commit when comparing results with this set.

| Project | Revision | Build and test instructions |
|---|---|---|
| [modem-core](https://github.com/kg7hf/modem-core) | `8836840f692331fb287f5e6d854e7fbc18f37f8f` | [Contributor guide](https://github.com/kg7hf/modem-core/blob/8836840f692331fb287f5e6d854e7fbc18f37f8f/CONTRIBUTING.md) |
| [radio-control](https://github.com/kg7hf/radio-control) | `5a0c58067ae4c935d3b5010ed40d806f4d2e469e` | [Build and install](https://github.com/kg7hf/radio-control/blob/5a0c58067ae4c935d3b5010ed40d806f4d2e469e/README.md) |
| [os-frameworks](https://github.com/kg7hf/os-frameworks) | `2e42869aaee7b96a6373931da098ac04462aaae5` | [Build and test](https://github.com/kg7hf/os-frameworks/blob/2e42869aaee7b96a6373931da098ac04462aaae5/docs/public-build.md) |
| [modem-firmware](https://github.com/kg7hf/modem-firmware) | `62279a5e70d50f6893fd6c8a713e04a90ea89f42` | [Dependencies, board builds and host tests](https://github.com/kg7hf/modem-firmware/blob/62279a5e70d50f6893fd6c8a713e04a90ea89f42/docs/public/build-and-test.md) |
| [modem-terminal](https://github.com/kg7hf/modem-terminal) | `4db417c1a0c5bebdb7ec1c82cb8d64f2f2551fe7` | [Build, tests and installation](https://github.com/kg7hf/modem-terminal/blob/4db417c1a0c5bebdb7ec1c82cb8d64f2f2551fe7/docs/build-and-test.md) |
| [waveform-generator](https://github.com/kg7hf/waveform-generator) | `bdb6ac3217cba8b1052b2fcbdec5dbf06535a02c` | [Project guide](https://github.com/kg7hf/waveform-generator/blob/bdb6ac3217cba8b1052b2fcbdec5dbf06535a02c/README.md) |

For each repository, run `git clone https://github.com/kg7hf/PROJECT.git`
then `git -C PROJECT checkout FULL_REVISION` using its row above. Initialize
public submodules where the project's guide requests them. Record
`git rev-parse HEAD` for this workspace with your results.

Start with core and radio installation, then the framework and consumer builds.
Build the waveform channel tools before configuring this workspace. The
[workspace README](../../README.md) gives the offline campaign build, CTest and
individual script commands. [Fixture installation](public-fixture-packages.md)
explains release downloads, local archives and the exact paths each suite needs.
Missing required inputs are errors; tests that were not selected are not passes.

The firmware and terminal expose 2G ALE. The core retains its existing public
188-110A/B serial-tone scope. These are source packages. A host test or firmware
cross-build does not establish live radio, audio, board or RF performance.
