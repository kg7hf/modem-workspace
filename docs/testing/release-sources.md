# Public source revisions and manual tests

Copyright (C) 2026 Paul R. Decker. SPDX-License-Identifier: GPL-3.0-or-later.

Use this compatible source set when reproducing the 2G ALE and M110 release.
All revisions are public Git commits. A repository's main branch can advance;
select the listed commit when comparing results with this set.

| Project | Revision | Build and test instructions |
|---|---|---|
| [modem-core](https://github.com/kg7hf/modem-core) | `e12e6460b83b9d9a9f49a8ffb44ed39d8cbb72c9` | [Contributor guide](https://github.com/kg7hf/modem-core/blob/e12e6460b83b9d9a9f49a8ffb44ed39d8cbb72c9/CONTRIBUTING.md) |
| [radio-control](https://github.com/kg7hf/radio-control) | `d525c0f48e4677a3689ad046e6f09810e2899174` | [Build and install](https://github.com/kg7hf/radio-control/blob/d525c0f48e4677a3689ad046e6f09810e2899174/README.md) |
| [os-frameworks](https://github.com/kg7hf/os-frameworks) | `2e42869aaee7b96a6373931da098ac04462aaae5` | [Build and test](https://github.com/kg7hf/os-frameworks/blob/2e42869aaee7b96a6373931da098ac04462aaae5/docs/public-build.md) |
| [modem-firmware](https://github.com/kg7hf/modem-firmware) | `e8a35d7a62e998900a74bc13fce4b0d6a63192ea` | [Dependencies, board builds and host tests](https://github.com/kg7hf/modem-firmware/blob/e8a35d7a62e998900a74bc13fce4b0d6a63192ea/docs/public/build-and-test.md) |
| [modem-terminal](https://github.com/kg7hf/modem-terminal) | `cd082e4b47e859073e18fec748fdd0dde0528219` | [Build, tests and installation](https://github.com/kg7hf/modem-terminal/blob/cd082e4b47e859073e18fec748fdd0dde0528219/docs/build-and-test.md) |
| [waveform-generator](https://github.com/kg7hf/waveform-generator) | `0db9e479171bfef1f29d1ae02a4b65406a18b18c` | [Project guide](https://github.com/kg7hf/waveform-generator/blob/0db9e479171bfef1f29d1ae02a4b65406a18b18c/README.md) |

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

The firmware and terminal expose 2G ALE; the firmware builds for the
STM32MP157D-DK1, the MIMXRT1170-EVK and the SK-AM64 (AM6442). The core
retains its existing public 188-110A/B serial-tone scope. These are source
packages. A host test or firmware cross-build does not establish live radio,
audio, board or RF performance.
