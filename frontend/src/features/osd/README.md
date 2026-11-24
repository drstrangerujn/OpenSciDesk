# OpenSciDesk workbench

[中文](README_zh.md)

| File | Responsibility |
| --- | --- |
| [`api.ts`](api.ts) | Typed same-origin models, review, connector, compute, document, migration and pack requests. |
| [`ui.tsx`](ui.tsx) | Cancelable reads, action feedback, dialogs and safe links. |
| [`WorkbenchOverlays.tsx`](WorkbenchOverlays.tsx) | Dashboard and sidebar dialog entry points. |
| [`OperonImport.tsx`](OperonImport.tsx) | Database import and recorded counts. |
| [`ArchiveModal.tsx`](ArchiveModal.tsx) | Cross-project search, memories and bibliographic exports. |
| [`EvidenceMemory.tsx`](EvidenceMemory.tsx) | Four-tier memory with supersession history. |
| [`JobsDrawer.tsx`](JobsDrawer.tsx) | SSH runbook status and hosted compute launcher. |
| [`ComputeSettings.tsx`](ComputeSettings.tsx) | Runbook editor and NVIDIA model catalog, credentials and jobs. |
| [`ConnectorSettings.tsx`](ConnectorSettings.tsx) | Scientific connector test search and MCP registry. |
| [`DualSlotBar.tsx`](DualSlotBar.tsx) | Composer reviewer and pack controls, shared slot state. |
| [`DomainPacks.tsx`](DomainPacks.tsx) | Active default domain pack and GitHub skill import. |
| [`ModelSettings.tsx`](ModelSettings.tsx) | Author and reviewer binding, OAuth status and quick comparison. |
| [`ReviewStyleTab.tsx`](ReviewStyleTab.tsx) | Review policy and style-gate tester. |
| [`OsdInspector.tsx`](OsdInspector.tsx) | Inspector modes, review anchors and reproducibility export. |
| [`DocxViewerEditor.tsx`](DocxViewerEditor.tsx) | Safe semantic preview and indexed prose edits. |
| [`PdfPageViewer.tsx`](PdfPageViewer.tsx) | Page navigation and quote highlighting. |
| [`LatexSplitEditor.tsx`](LatexSplitEditor.tsx) | Source editing, structural preview and MathML rendering. |
| [`ReviewPane.tsx`](ReviewPane.tsx) | Deterministic checks, cold-review findings and jump links. |
| [`LineagePane.tsx`](LineagePane.tsx) | Frozen plans, hash-chain integrity and snapshot fingerprints. |
| [`osd-ui.test.tsx`](osd-ui.test.tsx) | Shell, menus, dual-slot validation and document workflows. |
