# Retained M110 continuous inputs

These six synthetic test inputs preserve the complete one-hour PN11 payloads used
by the M110 serial-tone adaptive and SISO receiver regressions. The archives are
unchanged. This companion package supplies their redistribution notice and exact
input/asset manifests without repacking roughly 2 GB of already pinned data.

Copyright (C) 2026 Paul R. Decker (KG7HF).
SPDX-License-Identifier: GPL-3.0-or-later
The six dwell archives, their payloads, generated WAVs and accompanying metadata
are licensed under GNU GPL version 3 or (at your option) any later version.
See COPYING. No warranty.

Distribute this companion alongside all six dwell-*.tar.gz assets. The public
fixture catalogue pins the archives and every extracted member separately.
No archive contains a radio recording, speech or a station callsign payload:
the transmitted bytes are the O.153 PN11 pattern, not a text message. Each mode's
payload is rate * 3600 / 8 bytes. The checked inputs contain the complete payload,
not a shortened representative.

The retained generation recipe used seed 60000, SNR offset -0.40 dB and each mode's
specified channel condition. The manifests preserve the original tool hashes.
Rebuilding current transmitter/channel tools on a different compiler can produce
numerically different WAV bytes. Use the pinned archives for exact retained
regressions; use the public current-source campaign recipes for new measurements.
Do not relabel a regenerated result as the old retained capture or change its
expected hash merely to accept different data.

Installation example, with your local archive and a new output directory:

python tools/publishing/test_data/manage.py --package continuous-300l --archive dwell-300L.tar.gz --output inputs/300L

The output contains capture.wav and payload.bin. Install other modes in separate
directories. Missing or changed inputs fail; extraction rejects links, extra files,
duplicate members and path traversal. Anonymous download becomes available only
after the public release is approved, uploaded and the catalogue is updated.

See docs/testing/public-fixture-packages.md in the public test system for all
packages, consumer paths, local preparation and publication status.
