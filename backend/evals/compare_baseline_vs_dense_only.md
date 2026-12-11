# Comparison: baseline -> dense_only
| metric | baseline | dense_only | change |
|---|---|---|---|
| correctness | 83.2% | 87.5% | +4.33 pts |
| fully_correct | 74.3% | 75.0% | +0.74 pts |
| recall@1 | 60.9% | 14.9% | -46.04 pts |
| recall@3 | 68.8% | 19.8% | -49.01 pts |
| mrr | 0.69 | 0.17 | -0.51 |
| grounded_rate | 90.1% | 22.8% | -67.33 pts |
| hallucination_answerable | 16.8% | 17.9% | +1.03 pts |
| refusal_recall | 76.9% | 0.0% | -76.92 pts |
| latency_p50_s | 10.61 | 2.40 | -8.21 |
| latency_p95_s | 30.12 | 51.17 | +21.05 |