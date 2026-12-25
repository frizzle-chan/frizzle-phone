# frizzle-phone

[![codecov](https://codecov.io/gh/frizzle-chan/frizzle-phone/graph/badge.svg?token=RQSA7M18EY)](https://codecov.io/gh/frizzle-chan/frizzle-phone)
[![GitHub Release](https://img.shields.io/github/v/release/frizzle-chan/frizzle-phone)](https://github.com/frizzle-chan/frizzle-phone/releases/latest)

frizzle-phone allows you to use your favorite SIP VoIP phone to call into your favorite Discord voice channels.

For instance you can make it so dialing extension 100 will call your home server's vc and maybe extension 200 calls into your friend's server.

frizzle-phone is completely self-contained, you just run the server and point your SIP phone at it.
No other infrastructure is needed.

See [DESIGN.md](DESIGN.md) for architecture and internals.

## Features

- Functions as a SIP server that bridges Discord voice channel audio to your VoIP phone.
- Delightfully crunchy G.711 μ-law audio.
- Lightweight webapp for mapping Discord voice channels to phone extensions on the fly.

## Demo

https://github.com/user-attachments/assets/cea1d4cc-ff2c-44a8-afed-1600c8baabb2

## Compatibility

Right now frizzle-phone is optimized for my Cisco 7970G running 9.x SIP firmware negotiating G.711 μ-law.
But it should work for most SIP (RFC 3261) based phones. If it doesn't work with your phone, open an issue!

## Development

[Bazel](https://bazel.build/) tests everything and builds the container image. It and [uv](https://docs.astral.sh/uv/) are pinned in `aqua.yaml`; `aqua install` ([aqua](https://aquaproj.github.io/)) installs them.
On a Mac, Bazel also needs Xcode's command line tools.

```sh
bazel test //...          # pytest, ruff, ty, vulture, the wheel, davey
bazel run //:image.load   # the image, into docker or podman as frizzle-phone:dev
e2e/run frizzle-phone:dev # calls that image, next to a fake Discord
uv run pytest -k agc      # the quick way, without Bazel
```

Dependencies live in `pyproject.toml` and `uv.lock`: edit them with `uv add` and `uv lock --upgrade`, and Bazel follows.
[CLAUDE.md](CLAUDE.md) has the details, and [e2e/README.md](e2e/README.md) those of the end-to-end tests: what they cover, what they don't, and `e2e/verify-live`, which checks a deployment with a real call.
