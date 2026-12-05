package improvementanalysis

import (
	"context"
	"errors"
	"strings"
	"testing"
	"time"
)

// fixtureClock keeps created_at deterministic.
func fixtureClock() func() time.Time {
	moment := time.Date(2026, 1, 2, 3, 4, 5, 0, time.UTC)
	return func() time.Time { return moment }
}

func improvement(id, target, kind, title, detail string) Improvement {
	return Improvement{
		ID:         id,
		Target:     target,
		Kind:       kind,
		Title:      title,
		Detail:     detail,
		Status:     StatusPending,
		Source:     "workflow-postmortem",
		WorkflowID: "wf-" + id,
		CreatedAt:  time.Date(2026, 1, 1, 0, 0, 0, 0, time.UTC),
	}
}

const (
	dupTitleA       = "Fix flaky parser test"
	dupTitleA2      = "Fix flaky parser tests"
	dupDetailA      = "The parser test depends on map iteration order and fails at random."
	healthTitleA    = "Add a health endpoint to the planner API"
	healthDetail    = "The planner API has no health endpoint, so nothing can probe it."
	healthTitleB    = "Expose a health endpoint on the planner API"
	healthDetailB   = "Add a health endpoint to the planner API so the orchestrator can probe the planner."
	retryTitleA     = "Add retry to the GitHub client"
	retryDetailA    = "The GitHub client gives up on the first transient error."
	retryTitleB     = "Retry transient GitHub client failures"
	retryDetailB    = "The GitHub client should retry transient errors with backoff."
	chainTitleA     = "Log the reason a task was refused"
	chainDetailA    = "The improvements queue should record why a proposal was refused."
	chainTitleB     = "Log the reason a task was refused in the planner log"
	chainDetailB    = "The planner should log the reason a task was refused."
	chainTitleC     = "Add a planner log for refused tasks"
	chainDetailC    = "The planner log should say why a task was refused."
	unrelatedTitle  = "Improve the contrast of the admin UI dark theme"
	unrelatedDetail = "Secondary text in the dark theme fails WCAG AA contrast."
)

// TestAnalysisDedupCollapsesExactDuplicates proves the queue shrinks: three
// records that are the same proposal, worded slightly differently, come back as
// one entry that names every source it swallowed.
func TestAnalysisDedupCollapsesExactDuplicates(t *testing.T) {
	input := []Improvement{
		improvement("IMP-1", "clams", "bugfix", dupTitleA, dupDetailA),
		improvement("IMP-2", "clams", "bugfix", "fix flaky parser test!", dupDetailA),
		improvement("IMP-3", "clams", "bugfix", dupTitleA2, dupDetailA),
	}

	result, err := AnalyzeImprovements(context.Background(), input)
	if err != nil {
		t.Fatalf("AnalyzeImprovements: %v", err)
	}
	if len(result.Consolidated) != 1 {
		t.Fatalf("expected 1 consolidated entry, got %d: %+v", len(result.Consolidated), result.Consolidated)
	}
	if result.Duplicates != 2 {
		t.Errorf("expected 2 duplicate records collapsed, got %d", result.Duplicates)
	}
	if result.Merges != 0 {
		t.Errorf("expected no related merges, got %d", result.Merges)
	}
	got := result.Consolidated[0]
	if got.Title != dupTitleA {
		t.Errorf("canonical title = %q, want the first record's %q", got.Title, dupTitleA)
	}
	if got.Detail != dupDetailA {
		t.Errorf("duplicate collapse must not rewrite the body, got %q", got.Detail)
	}
	assertLineage(t, got, "IMP-1", "IMP-2", "IMP-3")
}

// TestAnalysisMergeRecordsSourceIDsLineage proves a related pair becomes one
// larger improvement whose SourceIDs field is the lineage of everything merged
// into it, and whose body keeps both contributions.
func TestAnalysisMergeRecordsSourceIDsLineage(t *testing.T) {
	a := improvement("IMP-10", "clams", "enhancement", healthTitleA, healthDetail)
	b := improvement("IMP-11", "clams", "enhancement", healthTitleB, healthDetailB)
	if score := Similarity(a.Body(), b.Body()); score < DefaultRelatedThreshold || score >= DefaultDuplicateThreshold {
		t.Fatalf("fixture is not a related-but-not-duplicate pair: score %.3f", score)
	}

	result, err := AnalyzeImprovements(context.Background(), []Improvement{a, b})
	if err != nil {
		t.Fatalf("AnalyzeImprovements: %v", err)
	}
	if len(result.Consolidated) != 1 {
		t.Fatalf("expected the related pair to merge into one entry, got %d", len(result.Consolidated))
	}
	if result.Merges != 1 {
		t.Errorf("expected 1 merged record, got %d", result.Merges)
	}
	merged := result.Consolidated[0]
	assertLineage(t, merged, "IMP-10", "IMP-11")
	if !strings.Contains(merged.Detail, healthDetail) {
		t.Errorf("merged body lost the canonical detail: %q", merged.Detail)
	}
	if !strings.Contains(merged.Detail, healthDetailB) {
		t.Errorf("merged body lost the absorbed detail: %q", merged.Detail)
	}
	if !strings.Contains(merged.Detail, "IMP-11") {
		t.Errorf("merged body should name where the extra text came from: %q", merged.Detail)
	}
	if merged.Kind != "enhancement" || merged.Target != "clams" {
		t.Errorf("merge must keep the canonical target/kind, got %q/%q", merged.Target, merged.Kind)
	}
	if len(merged.Evidence) != 2 {
		t.Fatalf("expected 2 evidence entries, got %d", len(merged.Evidence))
	}
	if !merged.Evidence[1].Merged || merged.Evidence[0].Merged {
		t.Errorf("evidence should mark only the absorbed source as merged: %+v", merged.Evidence)
	}
}

// TestAnalysisPassThroughLeavesUnrelatedUnchanged proves an improvement that
// matches nothing keeps its content and carries no lineage.
func TestAnalysisPassThroughLeavesUnrelatedUnchanged(t *testing.T) {
	single := improvement("IMP-20", "clams", "enhancement", unrelatedTitle, unrelatedDetail)
	input := []Improvement{
		single,
		improvement("IMP-21", "clams", "bugfix", dupTitleA, dupDetailA),
	}

	result, err := AnalyzeImprovements(context.Background(), input)
	if err != nil {
		t.Fatalf("AnalyzeImprovements: %v", err)
	}
	if len(result.Consolidated) != 2 {
		t.Fatalf("expected both records to pass through, got %d", len(result.Consolidated))
	}
	got := result.Consolidated[0]
	if got.Title != single.Title || got.Detail != single.Detail || got.Kind != single.Kind {
		t.Errorf("pass-through record was rewritten: %+v", got)
	}
	if len(got.SourceIDs) != 0 {
		t.Errorf("pass-through record must carry no lineage, got %v", got.SourceIDs)
	}
	if len(got.Evidence) != 0 {
		t.Errorf("pass-through record must carry no merge evidence, got %v", got.Evidence)
	}
	if got.ID != "IMP-20" || got.WorkflowID != "wf-IMP-20" {
		t.Errorf("pass-through record lost its identity: %+v", got)
	}
	if result.Duplicates != 0 || result.Merges != 0 {
		t.Errorf("nothing should have been collapsed: %+v", result)
	}
}

// TestAnalysisCompactPersistsPendingRecords proves the compacted list lands in
// the queue as ordinary pending proposals, which is what puts a consolidated
// improvement into the same open-issue lifecycle as a raw one.
func TestAnalysisCompactPersistsPendingRecords(t *testing.T) {
	store := NewMemoryStore()
	input := []Improvement{
		improvement("IMP-30", "clams", "enhancement", healthTitleA, healthDetail),
		improvement("IMP-31", "clams", "enhancement", healthTitleB, healthDetailB),
		improvement("IMP-32", "clams", "bugfix", dupTitleA, dupDetailA),
	}

	result, err := AnalyzeImprovements(context.Background(), input, WithStore(store), WithClock(fixtureClock()))
	if err != nil {
		t.Fatalf("AnalyzeImprovements: %v", err)
	}
	if result.Persisted != len(result.Consolidated) {
		t.Fatalf("persisted %d of %d consolidated records", result.Persisted, len(result.Consolidated))
	}
	if store.Len() != 2 {
		t.Fatalf("expected 2 proposals in the queue, got %d", store.Len())
	}
	pending, err := store.List(context.Background(), StatusPending)
	if err != nil {
		t.Fatalf("list: %v", err)
	}
	if len(pending) != 2 {
		t.Fatalf("expected 2 pending proposals, got %d", len(pending))
	}
	var merged *Improvement
	for i := range pending {
		if len(pending[i].SourceIDs) > 1 {
			merged = &pending[i]
		}
	}
	if merged == nil {
		t.Fatalf("the merged record was not persisted with its lineage: %+v", pending)
	}
	assertLineage(t, *merged, "IMP-30", "IMP-31")
	if merged.CreatedAt.IsZero() {
		t.Error("persisted record should carry a created_at")
	}
}

// TestAnalysisCompactIsIdempotentOnRerun proves a second pass over the stored
// queue converges: the same proposals come back, nothing collapses further.
func TestAnalysisCompactIsIdempotentOnRerun(t *testing.T) {
	store := NewMemoryStore()
	input := []Improvement{
		improvement("IMP-40", "clams", "enhancement", healthTitleA, healthDetail),
		improvement("IMP-41", "clams", "enhancement", healthTitleB, healthDetailB),
	}
	first, err := AnalyzeImprovements(context.Background(), input, WithStore(store), WithClock(fixtureClock()))
	if err != nil {
		t.Fatalf("first pass: %v", err)
	}
	second, err := AnalyzeImprovements(context.Background(), nil, WithStore(store), WithClock(fixtureClock()))
	if err != nil {
		t.Fatalf("second pass: %v", err)
	}
	if len(second.Consolidated) != len(first.Consolidated) {
		t.Fatalf("re-analysis changed the queue size: %d then %d", len(first.Consolidated), len(second.Consolidated))
	}
	if second.Duplicates != 0 || second.Merges != 0 {
		t.Errorf("re-analysis should collapse nothing further, got %+v", second)
	}
}

// TestAnalysisCompactScansStoreWhenNoInputGiven proves the scheduled entry
// point needs no arguments: with a store configured it reads the collected
// improvements itself.
func TestAnalysisCompactScansStoreWhenNoInputGiven(t *testing.T) {
	store := NewMemoryStore()
	for _, imp := range []Improvement{
		improvement("IMP-50", "clams", "bugfix", dupTitleA, dupDetailA),
		improvement("IMP-51", "clams", "bugfix", dupTitleA2, dupDetailA),
	} {
		if err := store.Save(context.Background(), imp); err != nil {
			t.Fatalf("seed: %v", err)
		}
	}
	result, err := AnalyzeImprovements(context.Background(), nil, WithStore(store))
	if err != nil {
		t.Fatalf("AnalyzeImprovements: %v", err)
	}
	if result.Scanned != 2 {
		t.Errorf("expected 2 scanned improvements, got %d", result.Scanned)
	}
	if len(result.Consolidated) != 1 {
		t.Fatalf("expected the queue to compact to 1, got %d", len(result.Consolidated))
	}
}

// TestAnalysisMergeUsesAdvisorForBorderlinePair proves the optional LLM assist
// decides the pairs text similarity could not place on its own.
func TestAnalysisMergeUsesAdvisorForBorderlinePair(t *testing.T) {
	low := improvement("IMP-60", "clams", "enhancement", retryTitleA, retryDetailA)
	high := improvement("IMP-61", "clams", "enhancement", retryTitleB, retryDetailB)
	score := Similarity(low.Body(), high.Body())
	if score >= DefaultRelatedThreshold || score < DefaultRelatedThreshold-DefaultAdvisoryBand {
		t.Fatalf("fixture is not inside the advisory band: %.3f", score)
	}
	asked := 0
	advisor := PromptAdvisor{Complete: func(_ context.Context, prompt string) (string, error) {
		asked++
		if !strings.Contains(prompt, retryTitleA) || !strings.Contains(prompt, retryTitleB) {
			t.Errorf("advisor prompt does not carry the pair: %q", prompt)
		}
		return `{"related": true}`, nil
	}}

	result, err := AnalyzeImprovements(context.Background(), []Improvement{low, high}, WithAdvisor(advisor))
	if err != nil {
		t.Fatalf("AnalyzeImprovements: %v", err)
	}
	if asked == 0 {
		t.Error("the advisor was never consulted for the borderline band")
	}
	if len(result.Consolidated) != 1 {
		t.Fatalf("expected the advisor to merge the pair, got %d entries", len(result.Consolidated))
	}
	assertLineage(t, result.Consolidated[0], "IMP-60", "IMP-61")
}

// TestAnalysisMergeAdvisorFailureIsNonFatal proves a dead model degrades to
// text-only grouping instead of failing the pass.
func TestAnalysisMergeAdvisorFailureIsNonFatal(t *testing.T) {
	low := improvement("IMP-70", "clams", "enhancement", retryTitleA, retryDetailA)
	high := improvement("IMP-71", "clams", "enhancement", retryTitleB, retryDetailB)
	advisor := PromptAdvisor{Complete: func(context.Context, string) (string, error) {
		return "", errors.New("model unreachable")
	}}
	result, err := AnalyzeImprovements(context.Background(), []Improvement{low, high}, WithAdvisor(advisor))
	if err != nil {
		t.Fatalf("an advisor failure must not fail the analysis: %v", err)
	}
	if len(result.Warnings) == 0 {
		t.Error("expected a warning recording the advisor failure")
	}
	if len(result.Consolidated) != 2 {
		t.Errorf("expected text-only grouping to keep both records, got %d", len(result.Consolidated))
	}
}

// TestAnalysisMergeNeverCrossesTargets proves a clams proposal and a claudio
// proposal that read alike stay separate: they are work in different codebases.
func TestAnalysisMergeNeverCrossesTargets(t *testing.T) {
	input := []Improvement{
		improvement("IMP-80", "clams", "enhancement", healthTitleA, healthDetail),
		improvement("IMP-81", "claudio", "enhancement", healthTitleA, healthDetail),
	}
	result, err := AnalyzeImprovements(context.Background(), input)
	if err != nil {
		t.Fatalf("AnalyzeImprovements: %v", err)
	}
	if len(result.Consolidated) != 2 {
		t.Fatalf("expected both targets to survive, got %d", len(result.Consolidated))
	}
}

// TestAnalysisCompactSkipsUnscannableRecords proves blank and already-terminal
// improvements are counted as skipped and never rewritten.
func TestAnalysisCompactSkipsUnscannableRecords(t *testing.T) {
	filed := improvement("IMP-90", "clams", "bugfix", "Filed proposal", "Already has an issue.")
	filed.Status = StatusFiled
	filed.IssueURL = "https://github.com/massimorofi/clams/issues/1"
	input := []Improvement{
		filed,
		improvement("IMP-91", "clams", "bugfix", "   ", "no title"),
		improvement("IMP-92", "", "bugfix", "no target", "x"),
		improvement("IMP-93", "clams", "bugfix", dupTitleA, dupDetailA),
	}
	result, err := AnalyzeImprovements(context.Background(), input)
	if err != nil {
		t.Fatalf("AnalyzeImprovements: %v", err)
	}
	if result.Skipped != 3 {
		t.Errorf("expected 3 skipped records, got %d", result.Skipped)
	}
	if len(result.Consolidated) != 1 || result.Consolidated[0].ID != "IMP-93" {
		t.Fatalf("expected only the scannable record back, got %+v", result.Consolidated)
	}
}

// TestAnalysisMergeChainIsTransitive proves A~B and B~C collapse into a single
// improvement naming all three sources, even though A and C do not resemble
// each other closely enough to link directly.
func TestAnalysisMergeChainIsTransitive(t *testing.T) {
	a := improvement("IMP-100", "clams", "enhancement", chainTitleA, chainDetailA)
	b := improvement("IMP-101", "clams", "enhancement", chainTitleB, chainDetailB)
	c := improvement("IMP-102", "clams", "enhancement", chainTitleC, chainDetailC)
	if score := Similarity(a.Body(), b.Body()); score < DefaultRelatedThreshold {
		t.Fatalf("fixture A and B are not related: %.3f", score)
	}
	if score := Similarity(b.Body(), c.Body()); score < DefaultRelatedThreshold {
		t.Fatalf("fixture B and C are not related: %.3f", score)
	}
	if score := Similarity(a.Body(), c.Body()); score >= DefaultRelatedThreshold {
		t.Fatalf("fixture A and C must only link through B: %.3f", score)
	}
	result, err := AnalyzeImprovements(context.Background(), []Improvement{a, b, c})
	if err != nil {
		t.Fatalf("AnalyzeImprovements: %v", err)
	}
	if len(result.Consolidated) != 1 {
		t.Fatalf("expected a transitive merge into one entry, got %d", len(result.Consolidated))
	}
	assertLineage(t, result.Consolidated[0], "IMP-100", "IMP-101", "IMP-102")
}

// TestAnalysisCompactRejectsInvertedThresholds proves the knobs are validated.
func TestAnalysisCompactRejectsInvertedThresholds(t *testing.T) {
	if _, err := AnalyzeImprovements(context.Background(), nil, WithThresholds(0.4, 0.8)); err == nil {
		t.Fatal("expected an error when the related threshold exceeds the duplicate threshold")
	}
}

// TestAnalysisSimilarityNormalization proves the text comparison itself:
// punctuation and case are invisible, stop words carry no weight, and unrelated
// bodies score low.
func TestAnalysisSimilarityNormalization(t *testing.T) {
	if got := NormalizeText("  Fix the Flaky--Parser TEST!! "); got != "fix flaky parser test" {
		t.Errorf("NormalizeText = %q", got)
	}
	if score := Similarity("Fix flaky parser test", "fix FLAKY parser   test"); score != 1 {
		t.Errorf("identical text should score 1, got %.3f", score)
	}
	if score := Similarity(healthTitleA, unrelatedTitle); score >= DefaultRelatedThreshold {
		t.Errorf("unrelated text scored %.3f, want below %.2f", score, DefaultRelatedThreshold)
	}
	if score := Similarity("", "anything"); score != 0 {
		t.Errorf("empty text should score 0, got %.3f", score)
	}
}

// TestAnalysisMergeWithoutIDsUsesFingerprintLineage proves every merged source
// is still nameable when the collected records carry no identifiers.
func TestAnalysisMergeWithoutIDsUsesFingerprintLineage(t *testing.T) {
	a := Improvement{Target: "clams", Kind: "enhancement", Title: healthTitleA, Detail: healthDetail}
	b := Improvement{Target: "clams", Kind: "enhancement", Title: healthTitleB, Detail: healthDetailB}
	result, err := AnalyzeImprovements(context.Background(), []Improvement{a, b})
	if err != nil {
		t.Fatalf("AnalyzeImprovements: %v", err)
	}
	if len(result.Consolidated) != 1 {
		t.Fatalf("expected a merge, got %d entries", len(result.Consolidated))
	}
	lineage := result.Consolidated[0].SourceIDs
	if len(lineage) != 2 {
		t.Fatalf("expected 2 lineage entries, got %v", lineage)
	}
	for _, id := range lineage {
		if len(id) != 40 {
			t.Errorf("expected a sha1 fingerprint in the lineage, got %q", id)
		}
	}
}

func assertLineage(t *testing.T, got Improvement, want ...string) {
	t.Helper()
	if len(got.SourceIDs) != len(want) {
		t.Fatalf("lineage = %v, want %v", got.SourceIDs, want)
	}
	for i := range want {
		if got.SourceIDs[i] != want[i] {
			t.Fatalf("lineage = %v, want %v", got.SourceIDs, want)
		}
	}
}
