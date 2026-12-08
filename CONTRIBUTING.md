# Contributing to OpenCapture

## Report a capture device

Use the [capture-device report](https://github.com/Scaptiq/OpenCapture/issues/new?template=capture-device.yml)
for any manufacturer's card. A report is useful even if the device appears only
in another Linux capture app. Include the exact model and revision if known, your
Linux distribution and kernel, what you tried, and what happened. Search for
your model in [existing reports](https://github.com/Scaptiq/OpenCapture/issues)
and add your results there if one already exists.

If OpenCapture sees the card, open **Diagnostics** and use **Copy diagnostics**.
You can describe what you observed without running commands. Review the report
before posting and remove serial numbers, usernames, and private paths.
[Capture devices](docs/CAPTURE_DEVICES.md) explains how to distinguish advertised
modes, actual Linux capture, and verification in OpenCapture.

## Submit a change

Link the device report in your pull request. Describe the affected capture path
and report which models, formats, and modes you verified. For implementation
work, start with the shared Linux capture path for standard V4L2 behavior. Keep
manufacturer-specific controls in the device code that owns them.

Use a small synthetic signal for regressions involving frame cadence, color
metadata, or HDMI audio. A moving test pattern helps check for dropped frames,
and two distinct tones help verify stereo. Include the generation steps and
expected result. Use material you can publish under the [project license](LICENSE).

For changes to the Rust capture bridge, run both feature configurations used
in [CI](.github/workflows/test.yml).

~~~sh
cargo test --locked
cargo test --locked --no-default-features
~~~

For changes to the desktop or OBS integration, include the OpenCapture and OBS
versions and the steps you used to reproduce the result on Linux. Label tests
that used generated inputs so readers can tell which results came from a card.
