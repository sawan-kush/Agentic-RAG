# RAG eval report - baseline
Questions: 114 | errors: 0 | cache hits: 0

## Retrieval (document level, answerable questions)
- Recall@1: 60.9%
- Recall@3: 68.8%
- MRR: 0.69

## Answer quality
- Correctness (avg): 0.83  |  fully correct: 74.3%
- Verifier-grounded answers (faithfulness proxy): 90.1%
- Hallucination on answerable questions: 16.8%

## Hallucination handling (unanswerable + false premise)
- Refusal recall (unanswerable questions correctly declined): 76.9%
- Refusal precision (refusals that were justified): 58.8%
- Hallucination rate on unanswerable: 15.4%

## Latency (cache hits excluded)
- p50: 10.61 s  |  p95: 30.12 s

## Correctness by question type
| group | n | avg correctness |
|---|---|---|
| complex | 15 | 0.90 |
| cross-document | 15 | 0.47 |
| false-premise | 1 | 1.00 |
| multi-hop | 8 | 0.94 |
| reasoning | 15 | 0.83 |
| simple | 47 | 0.90 |
| unanswerable | 13 | 0.85 |

## Correctness by difficulty
| group | n | avg correctness |
|---|---|---|
| Easy | 19 | 0.89 |
| Hard | 32 | 0.84 |
| Medium | 63 | 0.81 |

## Correctness and Recall@3 by source document
| source | n | correctness | recall@3 |
|---|---|---|---|
| 1796892976352_image.png | 7 | 0.71 | 0.0% |
| Indian_Independence_Movement.pdf | 24 | 0.79 | 68.8% |
| RaktSetu_Major_Project_Report__1_.docx | 30 | 0.95 | 96.7% |
| Screenshot_2026-12-10_141324.png | 15 | 0.70 | 6.7% |
| _OceanofPDF_com_Indias_Struggle_for_independence | 25 | 0.84 | 92.0% |

## Failure taxonomy
- Retrieval miss (expected document not returned): 15
- Incomplete or wrong reasoning (right document retrieved): 7
- Hallucination / contradicts source: 4
- Hallucinated answer to unanswerable question: 2

## Worst answers (correctness 0)

- **Q020** [Retrieval miss (expected document not returned)] How many people founded the Indian National Congress in December 1885, and which retired English ICS officer played an important role?
  - expected: Seventy-two political workers founded it; A.O. Hume played an important role.
  - got: The provided context does not mention the exact number of people who founded the Indian National Congress in December 1885, nor does it name the retired English
- **Q076** [Retrieval miss (expected document not returned)] Order the three listed projects chronologically and say how many months separate the earliest from the latest.
  - expected: Real-Time Face Recognition (Nov 2025), Embedding-Based Recommendation (May 2026), Multi-Agent RAG (Aug 2026). Nine months separate Nov 2025 and Aug 2026.
  - got: The provided context does not contain information about three listed projects, their timelines, or the months separating them.
- **Q087** [Retrieval miss (expected document not returned)] Compare how the short overview and the full book describe the end of the Non-Cooperation Movement.
  - expected: Both say it ended after the Chauri Chaura violence. The overview gives only 'February 1922'; the book adds 5 February 1922 as the incident (22 policemen killed)
  - got: The provided context consists entirely of excerpts from a single book ("India's Struggle for Independence" by Bipan Chandra) and does not include a separate "sh
- **Q095** [Retrieval miss (expected document not returned)] Does the short overview mention the Poona Pact, and where else is it covered?
  - expected: The overview does not mention it. The book covers it: separate electorates for the Depressed Classes were abandoned and reserved seats rose from 71 to 147.
  - got: Based on the provided context, the Poona Pact is mentioned in the text (specifically in document [1]), but the context does not contain a "short overview" separ
- **Q097** [Retrieval miss (expected document not returned)] What is the enrolment number of the person whose resume lists a CGPA of 7.63 and an AI internship at Onetab?
  - expected: 0808CL231124 (Sawan Kushwah, as listed in the RaktSetu report).
  - got: The provided context does not contain an enrolment number for the person whose resume lists a CGPA of 7.63 and an AI internship at Onetab (Sawan Kushwah).
- **Q098** [Retrieval miss (expected document not returned)] Do the resume and the RaktSetu report name the same institution and branch?
  - expected: Yes. Both name IPS Academy, Indore (the report says Institute of Engineering and Science) and the CSE AI & ML (AIML) department.
  - got: Based on the provided context, the documents mention the following institution and branch related to the RaktSetu report and its creators:

* **Institution:** I
- **Q099** [Retrieval miss (expected document not returned)] Is the RaktSetu project listed among the projects on the resume?
  - expected: No. The resume lists the Multi-Agent RAG System, the Embedding-Based Recommendation System and the Real-Time Face Recognition System.
  - got: IPS Academy, Institute of Engineering & Science, Indore.
- **Q101** [Retrieval miss (expected document not returned)] Is the monument in the photo discussed in the Bipan Chandra book?
  - expected: No. The book does not mention the Hawa Mahal.
  - got: Yes, the Hawa Mahal (Palace of Winds) in Jaipur, India—the monument shown in the photo—is located in the state of Rajasthan, and the book *India's Struggle for 
- **Q107** [Hallucinated answer to unanswerable question] Which regiment number did Mangal Pandey serve in, according to the book?
  - expected: Not answerable: the book does not mention Mangal Pandey.
  - got: According to the provided text, Mangal Pande served in the 34th Native Infantry.
- **Q113** [Hallucinated answer to unanswerable question] In what year was the building in the photo constructed, and by whom?
  - expected: Not answerable from the documents: the photo carries no construction date or builder information.
  - got: The Hawa Mahal in Jaipur was constructed in **1799**. It was commissioned by **Maharaja Sawai Pratap Singh** and designed by the architect **Lal Chand Ustad**.