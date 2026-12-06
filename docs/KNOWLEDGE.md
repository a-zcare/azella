# Knowledge base and OCR

The knowledge module indexes your documents into **workspaces** and answers questions with numbered citations (document title, page or section).

## Workspaces

| Workspace | Data class | Cloud AI by default |
| --- | --- | --- |
| personal | personal | yes |
| legal | sensitive | **no** (local models only) |
| business | personal | yes |
| finance | sensitive | **no** |
| projects | personal | yes |
| public | public | yes (the only workspace bot users outside the owner can read) |

Change a workspace in the console (Knowledge → Workspaces) or `PUT /api/v1/knowledge/workspaces/{name}` with `data_class`, `cloud_ai` and an optional list of allowed providers. When a workspace is local-only and no local model is configured, questions fail with "no AI model available" (HTTP 503) instead of falling back to the cloud; search still works.

## Adding documents

- **Folders**: add a source (console or `POST /api/v1/knowledge/sources`) inside `knowledge.roots` / `policy.filesystem_roots`. `sync` adds new files, re-indexes changed ones (by checksum) and removes deleted ones. Schedule `knowledge_sync` to keep it current.
- **Upload**: `POST /api/v1/knowledge/upload?workspace=legal` (multipart `file`, up to 50 MB).
- **Mail attachments**: the `mail_index_attachments` tool.

Formats: PDF (text layer, per page), DOCX, XLSX, CSV/TSV, TXT, Markdown, HTML, EML (with attachments), images and scanned PDFs via OCR. Office XML is parsed with entity expansion disabled; damaged files are reported, not indexed.

## Search and answers

Hybrid retrieval: SQLite FTS5 (BM25) or PostgreSQL full-text, plus vector similarity when an embedding route is configured (`[ai.routes] embed = [...]`). Without embeddings it uses full-text only. Answers cite sources as `[1]`, `[2]` with page numbers, and say when nothing relevant was found rather than guessing. Text in documents that looks like instructions is flagged and treated as data.

**Lightweight mode** (home server): no OCR, no local embedding model, cloud chat only for non-sensitive workspaces; full-text search keeps working.

## OCR

Two options, both optional:

1. **Tesseract on the same machine** — `sudo apt install tesseract-ocr tesseract-ocr-eng tesseract-ocr-rus tesseract-ocr-lav`, then `[knowledge] ocr = true`; languages via `AZELLA_OCR_LANGUAGES=eng+rus+lav`. About 150 MB RAM per page while running; on a small machine keep `max_parallel_tasks = 1`.
2. **OCR endpoint on another machine** (for example a Windows/WSL worker) — set `AZELLA_OCR_ENDPOINT` (and `AZELLA_OCR_TOKEN`). Nothing is uploaded unless this is set; use a VPN address, never a public URL.

### OCR endpoint

```
POST <AZELLA_OCR_ENDPOINT>
Authorization: Bearer <AZELLA_OCR_TOKEN>          (if set)
Content-Type: multipart/form-data; field "file" = the PDF or image

200 OK
{"pages": [{"page": 1, "text": "..."}, {"page": 2, "text": "..."}]}
```

Any service implementing this contract works. AZ Platform Document AI does not offer a stateless extraction endpoint of this shape today (it works through authenticated, company-scoped uploads and review), so a direct adapter is listed as planned in the [roadmap](ROADMAP.md); a thin wrapper service around Tesseract or Document AI is the current way to connect them.
