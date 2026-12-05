// Package improvementanalysis is the self-improvement compaction service.
//
// Clams collects improvements from several feeds (workflow postmortems, the
// Claudio learning APIs, manual triage), and the same underlying problem tends
// to arrive two or three times with different wording. The queue then fills
// with near-identical proposals and every one of them becomes an issue. This
// package scans the collected improvements and emits a compacted list:
//
//   - exact and near-exact duplicates collapse into a single entry;
//   - related improvements merge into one larger improvement whose record
//     carries a SourceIDs lineage field naming every improvement that was
//     folded into it;
//   - unrelated improvements pass through unchanged.
//
// Grouping is driven by normalized-text similarity (token overlap plus a
// rune-level edit-distance ratio over case-folded, punctuation-stripped,
// stop-word-free text). An optional Advisor — see PromptAdvisor, which wraps an
// injected LLM completion function — is consulted only for the borderline band
// below the related threshold, so the service degrades to pure text
// comparison when no model is configured and never fails because a model did.
//
// The entry point is [AnalyzeImprovements]. When a [Store] is configured the
// compacted list is persisted back as ordinary improvement records with status
// "pending", which is what puts them into the improvements listing and hence
// into the same open-issue lifecycle as anything else in the queue:
// pending -> accepted -> filed, where filing is the planner's improvements
// command opening one GitHub issue per accepted proposal. Nothing in this
// package files issues or decides accept/refuse; it only shrinks the queue and
// records where each consolidated entry came from.
//
// The persisted shape matches migrations/024_improvement_proposals.sql (the
// canonical improvement_proposals queue): one row per (target, title), status
// defaulting to pending, and the lineage stored in evidence_json as a JSON
// array of objects, the same shape clams.db.repo_improvements writes.
//
// [AnalyzeHandler] and [RegisterAnalyze] expose the engine over HTTP at
// [AnalyzePath] ("/api/improvements/analyze"): one request runs a compaction
// pass and answers with the consolidated list, which the improvements UI
// renders in place of the raw queue — each entry keeping the existing
// open-issue action, so the operator decides per improvement whether to file.
package improvementanalysis
