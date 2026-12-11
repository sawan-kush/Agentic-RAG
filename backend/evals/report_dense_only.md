# RAG eval report - dense_only
Questions: 114 | errors: 0 | cache hits: 0

## Retrieval (document level, answerable questions)
- Recall@1: 14.9%
- Recall@3: 19.8%
- MRR: 0.17

## Answer quality
- Correctness (avg): 0.88  |  fully correct: 75.0%
- Verifier-grounded answers (faithfulness proxy): 22.8%
- Hallucination on answerable questions: 17.9%

## Hallucination handling (unanswerable + false premise)
- Refusal recall (unanswerable questions correctly declined): 0.0%
- Refusal precision (refusals that were justified): n/a
- Hallucination rate on unanswerable: n/a

## Latency (cache hits excluded)
- p50: 2.40 s  |  p95: 51.17 s

## Correctness by question type
| group | n | avg correctness |
|---|---|---|
| complex | 8 | 0.81 |
| multi-hop | 4 | 0.75 |
| reasoning | 4 | 1.00 |
| simple | 12 | 0.92 |

## Correctness by difficulty
| group | n | avg correctness |
|---|---|---|
| Easy | 8 | 0.94 |
| Hard | 5 | 0.80 |
| Medium | 15 | 0.87 |

## Correctness and Recall@3 by source document
| source | n | correctness | recall@3 |
|---|---|---|---|
| Indian_Independence_Movement.pdf | 14 | 0.96 | 57.1% |
| _OceanofPDF_com_Indias_Struggle_for_independence | 14 | 0.79 | 85.7% |

## Failure taxonomy
- Hallucination / contradicts source: 4
- Incomplete or wrong reasoning (right document retrieved): 2
- Retrieval miss (expected document not returned): 1

## Worst answers (correctness 0)
