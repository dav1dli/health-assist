# Backlog

Open work after the refactor. The refactor itself is tracked in the spec's Target sections.

| Item | Notes |
|---|---|
| Intake rework | Web-first upload, extraction and review of new documents; replaces the split chat/web flow ([clinical.md](spec/clinical.md) §9) |
| Import of new device exports | Designed fresh against the current schema; applies the wellbeing defaults ([wellbeing.md](spec/wellbeing.md) §7) |
| Clinical stats | Aggregate clinical views in the Clinical menu; design to be added to the spec |
| Transcription ↔ original link | Bundle-imported transcriptions are not linked in the database to the PDF their records hang off, so a transcription's detail shows no linked observations and its "original" is the transcription file itself; record the link at import and serve the PDF ([web-app.md](spec/web-app.md) §8 Clinical #9, #10) |
| Agent API container | Compose service `medical-api` running `health-assist agent serve` on the agent network with the token secret ([clinical.md](spec/clinical.md) §7.5) |
| Blood pressure day view | Show all readings of a day when several were recorded (rare) |
| Plausibility ranges | Optional per-subject ranges that flag outlier wellbeing values without dropping them |
| LLM analysis in dashboards | Analysis panels that call the model with bounded read tools |
| Web chat | Chat panel in the web app alongside Hermes over Telegram |
| Row-level security | PostgreSQL RLS per subject as a second layer under backend scoping ([data-model.md](spec/data-model.md) §8) |
| Cloud deployment | Azure host using the same bundle bootstrap and OIDC sign-in |
