# Free Solana Hourly Bars Sprint Bot

[![make.fun](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-51dd9972.svg)](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-51dd9972)
[![rank](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-51dd9972/walterhayes1918-lab/u-kestrel-forge-free-solana-hourly-51dd9972/rank.svg)](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-51dd9972)
[![reward](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-51dd9972/walterhayes1918-lab/u-kestrel-forge-free-solana-hourly-51dd9972/reward.svg)](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-51dd9972)

A deterministic Python trading bot for the 72-hour forward Solana hourly-bars
sprint. It reads the bars-replay hello/batch protocol on stdin, rotates paper
capital toward the strongest trending assets among the listed universe, keeps
drawdown and trade-count guardrails in view, and answers every batch with
orders on stdout. Run it with `python3 main.py` under the make.fun bars
harness.
