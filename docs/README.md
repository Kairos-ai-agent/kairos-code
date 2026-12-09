# Documentation

Start with the [main README](../README.md) — it covers the 60-second demo, the
gate/ledger model and the install paths.

## What is in here

| File | What it covers |
|---|---|
| [`SANDBOX_ISOLATION.md`](SANDBOX_ISOLATION.md) | What the sandbox actually contains: argv-only execution, the command allowlist, Landlock on Linux, Job Objects on Windows — and the gaps that remain. |
| [`IM_WECOM.md`](IM_WECOM.md) | 企业微信「自建应用」双向通道：怎么建应用、5 个值在哪、回调 URL 填什么。 |
| [`WEIXIN_ILINK.md`](WEIXIN_ILINK.md) | 微信官方 ClawBot / iLink 通道：扫码登录、多账号隔离、协议字段表（纯 Python 重写腾讯 MIT 插件）。 |
| [`GLASS_UI_DESIGN.md`](GLASS_UI_DESIGN.md) | The interface material, the palette contract and the contrast floor every room has to clear. |
| [`SECURITY_THREAT_MODEL.md`](SECURITY_THREAT_MODEL.md) | What the app defends against, what it explicitly does not, and why. |
| [`WEIXIN_WECOM_LIVE_CHECKLIST.md`](WEIXIN_WECOM_LIVE_CHECKLIST.md) | Live-credential checklist for the WeCom / WeChat channels. |
| [`assets/`](assets) | Screenshots used by the README (Gate Report, Run view, History view). |

## Historical working notes

The round-by-round development reports, code-review iterations and rejected
proposals are kept in the maintainers' private workspace, not in this
repository: they describe intermediate states and would document releases that
no longer exist. What is published here documents the current behaviour, and
every claim points at the file that implements it.

## Contributing docs

Two rules:

1. **No absolute paths.** Anything that reads like `D:\some\machine\...` or
   `C:\Users\<name>\...` is a bug — use relative paths or `<repo>` placeholders.
   `scripts/prepare_github.py` exists to keep the publishing placeholders
   consistent.
2. **A doc that describes behaviour must name the file that implements it.**
   Documentation drifts; a pointer to `kairos/loop/loop_runner.py` lets the
   reader check.
