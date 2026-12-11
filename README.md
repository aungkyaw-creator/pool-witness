# Pool Witness

Pool Witness monitors reported USD reserves and indicative prices for a Solana mint across decentralized exchanges. It is for on-chain analysts who need to verify why an alert fired and see the underlying evidence.

The agent reads CoinGecko’s ranked Solana pools, matches each result by pool address, and keeps a local baseline. It follows the largest qualifying reserve decline into hourly history. When active venues disagree on price, it pulls both pools’ records and compares the latest closed hour they share. A quiet repeat scan skips the history requests.

## Run it

Pool Witness needs Python 3.9 or later on macOS or Linux. It uses the standard library.

1. Use an eligible CoinGecko Analyst API key or a free Demo API key.
2. Copy [.env.example](.env.example) to .env. Fill in the variable for your plan in your local file and limit its permissions to your account.
3. In the project directory run the following commands.

~~~sh
chmod 600 .env
set -a
. ./.env
set +a
python3 pool_witness.py --output report.md
~~~

For a Demo key, add --plan demo. The default mint is wrapped SOL. Point --mint at another Solana token to monitor it.

~~~sh
python3 pool_witness.py --interval 300 --runs 3 --output report.md
~~~

Omit --runs to continue watching until you stop it with Ctrl+C. The default rules investigate a reserve decline of at least 20% from a pool that held $25,000 or more in the previous sample, and a price spread of at least 50 basis points across qualifying DEXes. Set --reserve-floor, --drawdown-pct or --spread-bps to adjust those rules. A custom --state-dir gives a watch its own baseline.

Pool Witness also accepts --key-file with a file containing only the key and permissions limited to its owner. The key stays outside generated reports and request URLs.

## How CoinGecko API is used

- [Top Pools by Token Address](https://docs.coingecko.com/reference/top-pools-contract-address) supplies the pool list, reported reserves, mint-side USD prices and hourly volume. The agent reads the first ranked page and selects at most one active pool per DEX for quote comparisons. Its reference is the median price across those representatives.
- [Pool OHLCV by Pool Address](https://docs.coingecko.com/reference/pool-ohlcv-contract-address) supplies hourly closes for the mint. The agent filters out incomplete and empty intervals. For a price gap it checks both pools against the same closed UTC hour when available.
- Every report gives the observation time, request links, pool links and on-chain data credit. CoinGecko can return fewer pools or hours than requested. Reserve changes in USD can also reflect price moves. An outlier flags evidence worth examining and is not a trade recommendation.
- The first scan makes up to three read-only requests. A quiet repeat scan uses one. If a pool disappears from the ranked page, it is left out of the change comparison. An empty result or failed top-pool request preserves the previous baseline.

## How Solana is used

Solana mint addresses identify tokens, and Solana pool addresses join observations across scans. The agent reads on-chain DEX data specifically from CoinGecko’s solana network. For quote comparisons it verifies which side of each pool contains the requested mint.

## Demo

The screenshots show a live wrapped SOL run with a 10 bps demonstration threshold. The report included pool data from four active venues and followed the price gap into the latest closed hour shared by two pools.

![Live Solana pool scan](screenshots/live-scan.png)

![Hourly evidence and the shared close](screenshots/hourly-evidence.png)

## Tests

~~~sh
python3 -m unittest -v
~~~

Tests use synthetic fixtures to cover mint-side prices, pools falling out of the ranked sample, missing history, stale baselines, network errors and closed-hour comparison.

On-chain data powered by [CoinGecko API](https://www.coingecko.com/en/api).
