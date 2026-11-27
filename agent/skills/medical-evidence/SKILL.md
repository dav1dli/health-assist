---
name: medical-evidence
description: "Use when answering a medical-record question: retrieve bounded source-cited observations or document evidence without changing records or making treatment decisions."
---

# Retrieve and Explain Medical Evidence

1. Identify the user's original question, metric, source document and relevant date range. Ask for clarification if a result could refer to different assays, specimens or units; do not merge visits solely by date and laboratory.
2. Call the approved medical MCP history/document tools with a small limit. Discover identifiers with medical_coverage; use medical_search_documents then medical_read_document for relevant report sections, not just opening snippets. Hermes may prefix these tool names with mcp_medical_. If the registered tools are unavailable, state that limitation rather than using shell/file access as a workaround.
3. Retain dates, qualifiers, units, reference ranges, method, origin and source citations. If the original PDF is unavailable, state that the actual evidence is a reviewed transcription.
4. For numerical summaries use the exact-value summary tool, never mental aggregation of censored values or mixed units. It returns a sample mean, not a time-weighted physiological estimate.
5. Explain only what the evidence supports. Separate recorded facts and laboratory/clinician interpretations from assistant explanation, unknowns and possible discussion questions. Disclose missing preparation, coverage or timezone; use an explicit missing-data reason rather than a guessed value or mechanism.
6. Answer the original question first, concisely, with citations and uncertainty. Personal trends do not replace clinical references. Never repair a suspected OCR decimal from a reference range or interpret a reporting limit as exact.
7. If visit preparation is requested, assemble relevant dated facts and open questions for clinician review, not an AI-confirmed diagnosis or treatment protocol. Educational reasoning checklists and specialist personas are not independent clinical validation.
8. Offer any reminder, correction, import, export or third-party message only as a draft unless an authorized, scoped approval workflow exists and approves that exact action. Do not execute unsupported actions or approve your own extraction.

This is a reviewed generic skill template, not enabled self-modifying clinical logic. No patient-specific values belong in this file.