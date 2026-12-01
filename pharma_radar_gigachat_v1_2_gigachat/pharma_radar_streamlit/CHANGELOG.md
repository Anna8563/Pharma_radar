# Changelog

## 1.2.0 — GigaChat integration

- Added GigaChat REST client with OAuth token retrieval and in-memory token cache.
- Added configurable scope, model, API base URL and SSL certificate bundle settings.
- Added GigaChat connection test in Streamlit sidebar.
- Added LLM-assisted classification and MONDO candidate selection for ambiguous/unclassified Conditions only.
- Restricted model selections to MONDO IDs returned by OLS; only high-confidence exact/synonym matches can become graph nodes.
- Added manual-review statuses for broader, narrower, related, medium/low-confidence and invalid candidate suggestions.
- Added LLM result/error metadata to the Condition catalogue, exports and graph summary.
- Added `.env` template and documented secret handling.
- Added unit tests for OAuth caching, structured responses and MONDO candidate validation.

## 1.1.0

- Added deterministic Condition classification, MONDO matching improvements and clinical graph filtering.
