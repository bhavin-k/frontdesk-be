# AI configuration

Set `RECRUITMENT_SARVAM_API_KEY` in the private backend `.env.docker`. The shared document and matching workflow uses the following hosted models.

| Step | Model |
| --- | --- |
| Document and incoming application guard | Clef |
| Extraction, role checks and email reply classification | GLM-5.3 Flash |
| Semantic retrieval | EmbeddingGemma 2 |
| Final CV–JD grading | GLM-5.3, high reasoning effort |

The same Sarvam key is supplied to the voice agent through Compose. Refer to the [operations guide](phase2-operations.md) for mail, callback and tracing configuration.
