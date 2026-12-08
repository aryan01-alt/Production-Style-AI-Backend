# Retrieval evaluation

> 20 questions, top_k=5. Hit@k = share of questions with a relevant page in the top k results; MRR = mean of 1/rank of the first relevant result; PageRecall = share of expected pages found in the top k. Latency includes the query embedding. Rerank calls are cached by the gateway on repeat runs, so judge latency from the first run.

### All Questions

| mode | n | Hit@1 | Hit@3 | Hit@5 | MRR | PageRecall | mean ms | p50 ms | p95 ms |
|---|---|---|---|---|---|---|---|---|---|
| vector | 20 |  70.0% | 100.0% | 100.0% | 0.833 |  97.5% | 659 | 623 | 725 |
| hybrid | 20 |  90.0% | 100.0% | 100.0% | 0.950 |  95.0% | 660 | 624 | 726 |
| hybrid_rerank | 20 |  95.0% | 100.0% | 100.0% | 0.975 | 100.0% | 712 | 673 | 790 |

### Question Type: Exact

| mode | n | Hit@1 | Hit@3 | Hit@5 | MRR | PageRecall | mean ms | p50 ms | p95 ms |
|---|---|---|---|---|---|---|---|---|---|
| vector | 13 |  61.5% | 100.0% | 100.0% | 0.782 | 100.0% | 673 | 624 | 1308 |
| hybrid | 13 | 100.0% | 100.0% | 100.0% | 1.000 | 100.0% | 674 | 624 | 1309 |
| hybrid_rerank | 13 |  92.3% | 100.0% | 100.0% | 0.962 | 100.0% | 726 | 682 | 1377 |

### Question Type: Semantic

| mode | n | Hit@1 | Hit@3 | Hit@5 | MRR | PageRecall | mean ms | p50 ms | p95 ms |
|---|---|---|---|---|---|---|---|---|---|
| vector | 7 |  85.7% | 100.0% | 100.0% | 0.929 |  92.9% | 633 | 619 | 705 |
| hybrid | 7 |  71.4% | 100.0% | 100.0% | 0.857 |  85.7% | 634 | 620 | 706 |
| hybrid_rerank | 7 | 100.0% | 100.0% | 100.0% | 1.000 | 100.0% | 684 | 673 | 767 |

### End-to-end answers

| mode | n | CitationHit | CitationPrecision | HighConfidence | mean ms | p95 ms |
|---|---|---|---|---|---|---|
| vector | 20 | 100.0% |  81.5% |  80.0% | 5685 | 12307 |
| hybrid | 20 | 100.0% |  90.2% |  85.0% | 4340 | 15090 |
| hybrid_rerank | 20 |  95.0% |  89.5% |  90.0% | 3887 | 10147 |

### Rank of the first relevant result (- = not found)

| # | type | question | vector | hybrid | hybrid_rerank |
|---|---|---|---|---|---|
| 1 | exact | What was the Reliability Score and Tampering Probability obt... | 1 | 1 | 1 |
| 2 | exact | What was the Metadata Integrity and Authenticity Confidence ... | 1 | 1 | 1 |
| 3 | exact | What was the AI Generation Probability for the tested sample... | 1 | 1 | 1 |
| 4 | semantic | Which three vision models are used for AI analysis in Sectio... | 1 | 1 | 1 |
| 5 | semantic | What explainable AI technique is used to generate heatmaps i... | 2 | 1 | 1 |
| 6 | semantic | What cryptographic hashing algorithm is used to maintain evi... | 1 | 1 | 1 |
| 7 | exact | What is CustodyChainGuardian and what technology does it use... | 3 | 1 | 1 |
| 8 | exact | What does ConTrans-Detect combine to detect deepfake videos? | 2 | 1 | 1 |
| 9 | exact | What does the Multi-View Inconsistency Measurement (MVIM) ne... | 2 | 1 | 1 |
| 10 | exact | What filename was uploaded in Fig. 6 and what was its Reliab... | 1 | 1 | 2 |
| 11 | exact | What suspicious indicators were listed for know-the-pm.jpg i... | 3 | 1 | 1 |
| 12 | exact | How is Accuracy defined and calculated in Section V? | 1 | 1 | 1 |
| 13 | exact | How is Precision defined in Section V? | 1 | 1 | 1 |
| 14 | exact | How is Recall calculated in Section V? | 1 | 1 | 1 |
| 15 | exact | How is the F1-Score defined in Section V? | 1 | 1 | 1 |
| 16 | semantic | What happens immediately after digital evidence is uploaded ... | 1 | 1 | 1 |
| 17 | exact | How does the proposed platform improve over existing deepfak... | 2 | 1 | 1 |
| 18 | semantic | How does the system help investigators visually understand w... | 1 | 2 | 1 |
| 19 | semantic | Walk through the main stages of the proposed system workflow... | 1 | 1 | 1 |
| 20 | semantic | What limitation is mentioned in the conclusion regarding fur... | 1 | 2 | 1 |
