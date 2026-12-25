# 3-Layer Altcoin Monitor Spec

## Layer 1 – Hard Metrics (Pure Python)
- Poll Binance every 60s
- Metrics: OI, volume, long/short ratio, price change %, basic smart money proxies
- Anomaly detection with configurable thresholds
- Output: trigger event (coin, reason, metrics snapshot)
- Must support large & changing coin list easily

## Layer 2 – Local LLM Text Cleaning
- Triggered only by Layer 1
- Fetch last 2h news/titles/summaries + social (X / Binance Square / Reddit)
- Local Ollama cleans & judges relevance / sentiment / importance
- Output: structured judgment (pass / fail + short reason)

## Layer 3 – Alert
- Only if Layer 1 + Layer 2 both pass
- iMessage via Mac Mini (Tailscale)
- 30-min cooldown per coin
- Log everything

## Future
- Custom microstructure & signal modules
- New signal injection points
- Easy coin addition
