# Public source revisions and manual tests

Copyright (C) 2026 Paul R. Decker. SPDX-License-Identifier: GPL-3.0-or-later.

Use this compatible source set when reproducing the 2G ALE and M110 release.
All revisions are public Git commits. A repository's main branch can advance;
select the listed commit when comparing results with this set.

| Project | Revision | Build and test instructions |
|---|---|---|
| [modem-core](https://github.com/kg7hf/modem-core) | `066305602abefad3599f15b6dbbbc1760db6f089` | [Contributor guide](https://github.com/kg7hf/modem-core/blob/066305602abefad3599f15b6dbbbc1760db6f089/CONTRIBUTING.md) |
| [radio-control](https://github.com/kg7hf/radio-control) | `d525c0f48e4677a3689ad046e6f09810e2899174` | [Build and install](https://github.com/kg7hf/radio-control/blob/d525c0f48e4677a3689ad046e6f09810e2899174/README.md) |
| [os-frameworks](https://github.com/kg7hf/os-frameworks) | `2e42869aaee7b96a6373931da098ac04462aaae5` | [Build and test](https://github.com/kg7hf/os-frameworks/blob/2e42869aaee7b96a6373931da098ac04462aaae5/docs/public-build.md) |
| [modem-firmware](https://github.com/kg7hf/modem-firmware) | `f08bb1ab9bd23024174e678627c402c60fc7ce23` | [Dependencies, board builds and host tests](https://github.com/kg7hf/modem-firmware/blob/f08bb1ab9bd23024174e678627c402c60fc7ce23/docs/public/build-and-test.md) |
| [modem-terminal](https://github.com/kg7hf/modem-terminal) | `cee08a9f203d7e3cc4372955bfe44a61a166d3e3` | [Build, tests and installation](https://github.com/kg7hf/modem-terminal/blob/cee08a9f203d7e3cc4372955bfe44a61a166d3e3/docs/build-and-test.md) |
| [waveform-generator](https://github.com/kg7hf/waveform-generator) | `8a1c44095d47ca3beef0c6e3eb56896532af359a` | [Project guide](https://github.com/kg7hf/waveform-generator/blob/8a1c44095d47ca3beef0c6e3eb56896532af359a/README.md) |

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
