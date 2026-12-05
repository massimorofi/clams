package improvementanalysis

import (
	"context"
	"database/sql"
	"database/sql/driver"
	"encoding/json"
	"errors"
	"strings"
	"testing"
	"time"
)

// recordedQuery is one statement a fake DB saw.
type recordedQuery struct {
	query string
	args  []any
}

// fakeDB records the statements SQLStore emits. QueryContext fails on purpose:
// the read path is covered through listQuery and scanImprovement instead, and a
// driver is not available in a unit test.
type fakeDB struct {
	execs  []recordedQuery
	execOK sql.Result
	err    error
}

func (f *fakeDB) ExecContext(_ context.Context, query string, args ...any) (sql.Result, error) {
	f.execs = append(f.execs, recordedQuery{query: query, args: args})
	if f.err != nil {
		return nil, f.err
	}
	if f.execOK != nil {
		return f.execOK, nil
	}
	return driver.RowsAffected(1), nil
}

func (f *fakeDB) QueryContext(_ context.Context, _ string, _ ...any) (*sql.Rows, error) {
	return nil, errors.New("fakeDB has no rows")
}

// TestCompactSQLStoreSaveWritesPendingProposal proves a consolidated record
// lands in the canonical queue as a pending proposal keyed by (target, title),
// carrying its lineage in evidence_json.
func TestCompactSQLStoreSaveWritesPendingProposal(t *testing.T) {
	db := &fakeDB{}
	store := NewSQLStoreWithDB(db)
	store.now = fixtureClock()

	merged := Improvement{
		ID:        "IMP-1",
		Target:    "clams",
		Kind:      "enhancement",
		Title:     healthTitleA,
		Detail:    mergeDetail([]Improvement{{Title: healthTitleA, Detail: healthDetail}, {ID: "IMP-2", Title: healthTitleB, Detail: healthDetailB}}),
		SourceIDs: []string{"IMP-1", "IMP-2"},
		Evidence: []EvidenceEntry{
			{SourceID: "IMP-1", Title: healthTitleA},
			{SourceID: "IMP-2", Title: healthTitleB, Merged: true},
		},
	}
	if err := store.Save(context.Background(), merged); err != nil {
		t.Fatalf("Save: %v", err)
	}
	if len(db.execs) != 1 {
		t.Fatalf("expected one statement, got %d", len(db.execs))
	}
	query := db.execs[0].query
	for _, want := range []string{"INSERT INTO improvement_proposals", "ON CONFLICT(target, title) DO UPDATE", "WHERE improvement_proposals.status <> 'filed'"} {
		if !strings.Contains(query, want) {
			t.Errorf("statement missing %q:\n%s", want, query)
		}
	}
	args := db.execs[0].args
	if len(args) != 11 {
		t.Fatalf("expected 11 bound values, got %d: %v", len(args), args)
	}
	if args[2] != "clams" || args[4] != healthTitleA {
		t.Errorf("unexpected target/title: %v", args)
	}
	if args[8] != StatusPending {
		t.Errorf("a consolidated record must be written as %q so it enters the open-issue lifecycle, got %v", StatusPending, args[8])
	}
	if args[6] != merged.Fingerprint() {
		t.Errorf("fingerprint = %v, want %v", args[6], merged.Fingerprint())
	}
	if args[10] != "2026-01-02T03:04:05.000Z" {
		t.Errorf("created_at = %v, want the queue's millisecond UTC format", args[10])
	}
	evidenceJSON, ok := args[7].(string)
	if !ok {
		t.Fatalf("evidence_json is not text: %T", args[7])
	}
	var entries []EvidenceEntry
	if err := json.Unmarshal([]byte(evidenceJSON), &entries); err != nil {
		t.Fatalf("evidence_json is not the queue's JSON array of objects: %v", err)
	}
	if len(entries) != 2 || entries[0].SourceID != "IMP-1" || entries[1].SourceID != "IMP-2" {
		t.Fatalf("lineage did not survive into evidence_json: %s", evidenceJSON)
	}
}

// TestCompactSQLStoreSavePropagatesErrors proves a failed write is reported
// rather than swallowed.
func TestCompactSQLStoreSavePropagatesErrors(t *testing.T) {
	db := &fakeDB{err: errors.New("database is locked")}
	store := NewSQLStoreWithDB(db)
	err := store.Save(context.Background(), improvement("IMP-1", "clams", "bugfix", dupTitleA, dupDetailA))
	if err == nil || !strings.Contains(err.Error(), "database is locked") {
		t.Fatalf("expected the driver error to surface, got %v", err)
	}
}

// TestCompactSQLStoreListQueryShape proves the read path selects the queue
// columns, filters by status when asked and orders newest first.
func TestCompactSQLStoreListQueryShape(t *testing.T) {
	store := NewSQLStoreWithDB(&fakeDB{})
	all, args := store.listQuery("")
	if len(args) != 0 {
		t.Errorf("an empty status must not bind anything, got %v", args)
	}
	if strings.Contains(all, "WHERE") {
		t.Errorf("an empty status must not filter: %s", all)
	}
	if !strings.Contains(all, "ORDER BY created_at DESC, id DESC") {
		t.Errorf("listing must be newest first: %s", all)
	}
	filtered, filteredArgs := store.listQuery(StatusPending)
	if !strings.Contains(filtered, "WHERE status = ?") {
		t.Errorf("status filter missing: %s", filtered)
	}
	if len(filteredArgs) != 1 || filteredArgs[0] != StatusPending {
		t.Errorf("status not bound: %v", filteredArgs)
	}
	if _, err := store.List(context.Background(), StatusPending); err == nil {
		t.Error("expected the query error to surface")
	}
}

// TestCompactSQLStoreRowRoundTripsLineage proves a stored row reads back as an
// improvement whose SourceIDs lineage was recovered from evidence_json.
func TestCompactSQLStoreRowRoundTripsLineage(t *testing.T) {
	evidence := []EvidenceEntry{
		{SourceID: "IMP-1", Title: healthTitleA},
		{SourceID: "IMP-2", Title: healthTitleB, Merged: true},
	}
	encoded, err := json.Marshal(evidence)
	if err != nil {
		t.Fatal(err)
	}
	scan := func(dest ...any) error {
		if len(dest) != 11 {
			t.Fatalf("expected 11 destinations, got %d", len(dest))
		}
		*dest[0].(*int64) = 7
		*dest[1].(*string) = "wf-1"
		*dest[2].(*string) = Source
		*dest[3].(*string) = "clams"
		*dest[4].(*string) = "enhancement"
		*dest[5].(*string) = healthTitleA
		*dest[6].(*string) = "merged body"
		*dest[7].(*sql.NullString) = sql.NullString{String: string(encoded), Valid: true}
		*dest[8].(*string) = StatusPending
		*dest[9].(*string) = ""
		*dest[10].(*sql.NullString) = sql.NullString{String: "2026-01-02T03:04:05.000Z", Valid: true}
		return nil
	}
	got, err := scanImprovement(scan)
	if err != nil {
		t.Fatalf("scanImprovement: %v", err)
	}
	if got.ID != "7" {
		t.Errorf("ID = %q, want the row id as text", got.ID)
	}
	assertLineage(t, got, "IMP-1", "IMP-2")
	if got.Status != StatusPending {
		t.Errorf("status = %q", got.Status)
	}
	if got.CreatedAt.IsZero() {
		t.Error("created_at should parse")
	}
	if len(got.Evidence) != 2 || !got.Evidence[1].Merged {
		t.Errorf("evidence did not round-trip: %+v", got.Evidence)
	}
}

// TestCompactSQLStoreRowToleratesLegacyEvidence proves a row written before the
// lineage existed still scans, with no lineage rather than an error.
func TestCompactSQLStoreRowToleratesLegacyEvidence(t *testing.T) {
	scan := func(dest ...any) error {
		*dest[0].(*int64) = 8
		*dest[1].(*string) = ""
		*dest[2].(*string) = "workflow-postmortem"
		*dest[3].(*string) = "clams"
		*dest[4].(*string) = "bugfix"
		*dest[5].(*string) = dupTitleA
		*dest[6].(*string) = dupDetailA
		*dest[7].(*sql.NullString) = sql.NullString{}
		*dest[8].(*string) = StatusPending
		*dest[9].(*string) = ""
		*dest[10].(*sql.NullString) = sql.NullString{String: "not-a-timestamp", Valid: true}
		return nil
	}
	got, err := scanImprovement(scan)
	if err != nil {
		t.Fatalf("scanImprovement: %v", err)
	}
	if len(got.SourceIDs) != 0 || len(got.Evidence) != 0 {
		t.Errorf("expected no lineage, got %v / %v", got.SourceIDs, got.Evidence)
	}
	if !got.CreatedAt.IsZero() {
		t.Errorf("an unparseable timestamp must leave created_at zero, got %v", got.CreatedAt)
	}
}

// TestCompactMemoryStoreUpsertsAndLists proves the in-memory queue behaves like
// the real one: upsert by (target, title), newest first, status filter.
func TestCompactMemoryStoreUpsertsAndLists(t *testing.T) {
	store := NewMemoryStore()
	first := improvement("IMP-1", "clams", "bugfix", dupTitleA, dupDetailA)
	second := improvement("IMP-2", "clams", "bugfix", "Fix the flaky parser test", dupDetailA)
	third := improvement("IMP-3", "clams", "bugfix", unrelatedTitle, unrelatedDetail)
	third.Status = StatusFiled
	third.CreatedAt = first.CreatedAt.Add(time.Hour)
	for _, imp := range []Improvement{first, second, third} {
		if err := store.Save(context.Background(), imp); err != nil {
			t.Fatalf("save: %v", err)
		}
	}
	if store.Len() != 2 {
		t.Fatalf("expected the dedupe key to collapse the pair, got %d rows", store.Len())
	}
	pending, err := store.List(context.Background(), StatusPending)
	if err != nil {
		t.Fatalf("list: %v", err)
	}
	if len(pending) != 1 || pending[0].ID != "IMP-2" {
		t.Fatalf("expected only the upserted pending row, got %+v", pending)
	}
	every, err := store.List(context.Background(), "")
	if err != nil {
		t.Fatalf("list: %v", err)
	}
	if len(every) != 2 || every[0].ID != "IMP-3" {
		t.Fatalf("expected newest first across statuses, got %+v", every)
	}
	if err := store.Save(context.Background(), Improvement{Target: "clams"}); err == nil {
		t.Error("expected a titleless improvement to be rejected")
	}
}

// TestCompactMemoryStoreCopiesAreIndependent proves stored lineage is not
// aliased to the caller's slice.
func TestCompactMemoryStoreCopiesAreIndependent(t *testing.T) {
	store := NewMemoryStore()
	imp := improvement("IMP-1", "clams", "bugfix", dupTitleA, dupDetailA)
	imp.SourceIDs = []string{"IMP-1", "IMP-2"}
	if err := store.Save(context.Background(), imp); err != nil {
		t.Fatalf("save: %v", err)
	}
	imp.SourceIDs[0] = "MUTATED"
	stored, err := store.List(context.Background(), StatusPending)
	if err != nil {
		t.Fatalf("list: %v", err)
	}
	assertLineage(t, stored[0], "IMP-1", "IMP-2")
}

// TestCompactEvidenceMarshalFallsBackToLineage proves lineage alone is enough
// to populate evidence_json.
func TestCompactEvidenceMarshalFallsBackToLineage(t *testing.T) {
	raw := marshalEvidence(Improvement{SourceIDs: []string{"IMP-1", "IMP-2"}})
	var entries []EvidenceEntry
	if err := json.Unmarshal([]byte(raw), &entries); err != nil {
		t.Fatalf("evidence_json invalid: %v", err)
	}
	if len(entries) != 2 || entries[1].SourceID != "IMP-2" {
		t.Fatalf("lineage not encoded: %s", raw)
	}
	if got := marshalEvidence(Improvement{}); got != "[]" {
		t.Errorf("empty evidence = %q, want []", got)
	}
	if entries := unmarshalEvidence("{not json"); entries != nil {
		t.Errorf("malformed evidence should decode to nothing, got %+v", entries)
	}
	if ids := lineageFromEvidence([]EvidenceEntry{{Title: "no id"}}); ids != nil {
		t.Errorf("expected no lineage, got %v", ids)
	}
}

// TestCompactTimestampFormat matches now_s() in clams.db.repo_improvements.
func TestCompactTimestampFormat(t *testing.T) {
	got := formatTimestamp(time.Date(2026, 12, 5, 9, 8, 7, 654321000, time.UTC))
	if got != "2026-12-05T09:08:07.654Z" {
		t.Errorf("formatTimestamp = %q", got)
	}
}
