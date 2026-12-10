---
name: appman-compliance-docs
description: Find AppMan's current compliance documents (policies PM-*, procedures PP-*, forms FR-*, work instructions WI-*, certificates CER, ISO 27001 / ISO 29110 / CSA STAR evidence) through the FR-HR-001 Document Master List before searching Drive. Use for security questionnaires, vendor assessments, audits, CAB requests or any task that cites an AppMan policy, form or certificate.
---

# AppMan compliance documents

The source of truth is **FR-HR-001 "Document Master List"**, a Google Sheet:
https://docs.google.com/spreadsheets/d/1ax2iJLFefGOJBtoIYFr1aqzgGsGFIsqvQgZG5JdvyLU (tabs CER, AN, AIMS, PM, PP, FR, WI, SP).
Each row has the code, the current name and version, the owner and review date; the name cell links to the document.

Always look a document up there first. Searching Drive by filename finds stale copies, and filenames often carry the wrong
version (a questionnaire once cited old versions and the COO had to correct them).

## How

July's helper reads the live sheet and Drive with the owner's `gws` login (read only):

```sh
H=~/.hermes/skills/appman/appman-iso-docs/scripts/iso_doc.py
/usr/bin/python3 -I $H find PM-CF-001     # live row(s): name, version, owner, review date, link, file id
/usr/bin/python3 -I $H find "incident"    # words instead of a code: searches every tab
/usr/bin/python3 -I $H fetch PP-CF-004    # saves the document to ~/.cache/july-iso/ and prints the path
/usr/bin/python3 -I $H fetch-id <fileId>  # a specific Drive file
```

Run it from a directory outside any repo (e.g. `cd /private/tmp`). Code taxonomy, certificate numbers and more:
`~/.hermes/skills/appman/appman-iso-docs/SKILL.md` (July's skill; read it, don't edit it). A copy of the list is in its
`references/master-list.md`; the live sheet wins when they differ. The vault's `SaaS/shared/company-policies-master-list.md`
is older (2026-05): don't cite versions from it.

## Known gaps in the sheet (2026-12-10)

- The CER links for ISO 27001 and CSA STAR open the expired certificates (renamed EXPIRED-2025 / EXPIRED-2024). The current
  ones are "APPMAN-ISO/IEC-27001-2026" and "APPMAN-CSA-STAR-2026": search Drive for those names.
- The FR-SS-001 link opens a filled incident report, not the blank form.

## Rules

- Read only: never edit, move, share or delete Drive files or the master list.
- Cite each document by code, version and review date. These are internal documents: quote what answers the question,
  don't paste whole documents into Slack or client files.
- Client-facing text (from the COO): write "section", not "§".
