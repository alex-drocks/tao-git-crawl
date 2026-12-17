# On-Chain Source

`tao-git-crawl` reads subnet identity metadata from:

```text
SubtensorModule.SubnetIdentitiesV3(netuid) -> Option<SubnetIdentityV3>
```

Regular subnets are the active netuids in `NetworksAdded`, from `1` up to the chain's `u16` limit; Finney passed 128
active subnets in December 2026. Netuid `0` is the Bittensor root network and is excluded from resolver/crawler input.

GitHub discovery uses these `SubnetIdentityV3` fields:

- `github_repo`
- `subnet_url`
- `description`
- `additional`
- `subnet_contact`

`github_repo` is the primary source. The other fields are fallback text sources, scanned only when `github_repo` contains
no valid GitHub repository or owner URL; they never add targets alongside a resolving `github_repo`.

Exact repository URLs and bare `owner/repo` values become repository targets. GitHub owner roots become owner targets. Subnets with no usable GitHub target are written to `unresolved.json`.

Live chain reads use the optional `chain` extra:

```bash
python3.12 -m pip install -e '.[chain]'
tao-git-crawl resolve --network finney --output-dir out/tao
```

The default Finney endpoint is `wss://entrypoint-finney.opentensor.ai:443`. Use `--endpoint` to query another node.
