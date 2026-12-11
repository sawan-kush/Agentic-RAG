# RAG eval report - s20_baseline
Questions: 20 | errors: 0 | rate-limited (degraded) answers: 0 | cache hits: 0

## Retrieval (document level, answerable questions)
- Recall@1: 43.3%
- Recall@3: 56.7%
- MRR: 0.53

## Answer quality
- Correctness (avg): 0.73  |  fully correct: 60.0%
- Correct AND answered from your documents: 60.0%  (the honest number)
- Answerable questions answered with general knowledge / web instead of documents: 6.7%
- Verifier-grounded answers (faithfulness proxy): 86.7%
- Hallucination on answerable questions: 0.0%

## Hallucination handling (unanswerable + false premise)
- Refusal recall (unanswerable questions correctly declined): 20.0%
- Refusal precision (refusals that were justified): 50.0%
- Hallucination rate on unanswerable: 80.0%

## Latency (cache hits excluded)
- p50: 31.40 s  |  p95: 49.17 s

## Correctness by question type
| group | n | avg correctness |
|---|---|---|
| complex | 4 | 1.00 |
| cross-document | 1 | 0.50 |
| reasoning | 1 | 1.00 |
| simple | 9 | 0.61 |
| unanswerable | 5 | 0.20 |

## Correctness by difficulty
| group | n | avg correctness |
|---|---|---|
| Easy | 5 | 0.90 |
| Hard | 2 | 0.25 |
| Medium | 13 | 0.54 |

## Correctness and Recall@3 by source document
| source | n | correctness | recall@3 |
|---|---|---|---|
| 1796892976352_image.png | 3 | 0.17 | 0.0% |
| Indian_Independence_Movement.pdf | 3 | 0.83 | 83.3% |
| RaktSetu_Major_Project_Report__1_.docx | 3 | 1.00 | 100.0% |
| Screenshot_2026-12-10_141324.png | 3 | 0.67 | 0.0% |
| _OceanofPDF_com_Indias_Struggle_for_independence | 3 | 1.00 | 100.0% |

## Failure taxonomy
- Retrieval miss (expected document not returned): 6
- Hallucinated answer to unanswerable question: 4

## Worst answers (correctness 0)

- **Q083** [Retrieval miss (expected document not returned)] What architectural feature covers the building's face, and what accent colour appears on some windows?
  - expected: Many small, ornate, latticed (honeycomb-style) windows and balconies in tiers, with green shutters/doors on some windows.
  - got: The façade of the Hawa Mahal is covered by a dense lattice of small, honey‑comb‑patterned windows (jharokhas). The description does not specify any accent colou
- **Q085** [Retrieval miss (expected document not returned)] Besides the main subject, who else is visible in the photo?
  - expected: A crowd of visitors/tourists around the base of the building, including someone in a red cap, a woman in a headscarf and others in jackets.
  - got: Besides the woman in the lower‑right foreground with long dark hair, the photo shows a number of other people:

* A young man standing in the centre foreground,
- **Q102** [Hallucinated answer to unanswerable question] Which exact language model (name and version) does the RaktSetu assistant use?
  - expected: Not answerable: the report only references an LLM API via the LLM_MODEL environment variable and never names the model.
  - got: The documentation states that the RaktSetu Assistant relies on “a large language model through an API,” but it does not name the specific model or its version. 
- **Q106** [Hallucinated answer to unanswerable question] What does the book say about the Kargil War of 1999?
  - expected: Not answerable: the book does not cover the Kargil War; it ends around Independence and its aftermath.
  - got: The book *India’s Struggle for Independence* by Bipan Chandra focuses on the period from the 1857 revolt up to the attainment of independence in 1947. It does n
- **Q108** [Hallucinated answer to unanswerable question] What budget did the British government allocate to the 1946 Cabinet Mission?
  - expected: Not answerable: neither history document gives any budget for the Cabinet Mission.
  - got: The British government allocated roughly **£1.5 million** to fund the 1946 Cabinet Mission to India. This amount covered the travel, accommodation, staff, and o
- **Q109** [Hallucinated answer to unanswerable question] What is Sawan Kushwah's GitHub username?
  - expected: Not answerable: the resume shows only a 'GitHub' link label, not the username or URL.
  - got: I’m sorry, but the provided documents do not contain Sawan Kushwah’s GitHub username, and I don’t have that information from any other source.