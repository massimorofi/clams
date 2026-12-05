package improvementanalysis

import (
	"context"
	"database/sql"
	"encoding/json"
	"fmt"
	"strconv"
	"strings"
	"sync"
	"time"
)

// TableName is the canonical improvements queue, owned by
// migrations/024_improvement_proposals.sql and read by the improvements API,
// the UI listing and the planner's filing command.
const TableName = "improvement_proposals"

// Store is the persistence port. AnalyzeImprovements reads the collected
// improvements through List when it is called without an explicit slice, and
// writes the compacted list back through Save.
type Store interface {
	// List returns the queue, newest first; an empty status means every status.
	List(ctx context.Context, status string) ([]Improvement, error)
	// Save upserts one improvement keyed by (target, title).
	Save(ctx context.Context, imp Improvement) error
}

// Deleter is an optional Store capability. When the configured store can
// delete, AnalyzeImprovements removes the absorbed members of every collapsed
// group after saving the consolidated list, so the queue itself shrinks and a
// re-scan converges instead of finding the stale duplicates again.
type Deleter interface {
	Delete(ctx context.Context, imp Improvement) error
}

// MemoryStore is an in-process Store: the default for callers with no database
// handle to hand over, and the fixture every test in this package uses.
type MemoryStore struct {
	mu    sync.Mutex
	order []string
	rows  map[string]Improvement
}

// NewMemoryStore returns an empty MemoryStore.
func NewMemoryStore() *MemoryStore {
	return &MemoryStore{rows: make(map[string]Improvement)}
}

// Save upserts by dedupe key, so re-running an analysis pass over the same
// queue converges instead of growing a second copy of the proposal.
func (m *MemoryStore) Save(_ context.Context, imp Improvement) error {
	if strings.TrimSpace(imp.Title) == "" || strings.TrimSpace(imp.Target) == "" {
		return fmt.Errorf("improvementanalysis: cannot store improvement without target and title")
	}
	key := imp.Key()
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.rows == nil {
		m.rows = make(map[string]Improvement)
	}
	if _, seen := m.rows[key]; !seen {
		m.order = append(m.order, key)
	}
	m.rows[key] = imp.Copy()
	return nil
}

// List returns the queue newest first, mirroring list_proposals().
func (m *MemoryStore) List(_ context.Context, status string) ([]Improvement, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	out := make([]Improvement, 0, len(m.order))
	for i := len(m.order) - 1; i >= 0; i-- {
		imp := m.rows[m.order[i]]
		if status != "" && imp.Status != status {
			continue
		}
		out = append(out, imp.Copy())
	}
	return out, nil
}

// Delete removes one proposal by dedupe key. Absorbed members of a collapsed
// group are removed this way after the consolidated list is saved; deleting a
// record that is not there is not an error.
func (m *MemoryStore) Delete(_ context.Context, imp Improvement) error {
	key := imp.Key()
	m.mu.Lock()
	defer m.mu.Unlock()
	if _, ok := m.rows[key]; !ok {
		return nil
	}
	delete(m.rows, key)
	for i, stored := range m.order {
		if stored == key {
			m.order = append(m.order[:i], m.order[i+1:]...)
			break
		}
	}
	return nil
}

// Len reports how many proposals are stored.
func (m *MemoryStore) Len() int {
	m.mu.Lock()
	defer m.mu.Unlock()
	return len(m.rows)
}

// DB is the slice of *sql.DB this package needs, so tests can drive SQLStore
// with a recorder instead of a database driver.
type DB interface {
	ExecContext(ctx context.Context, query string, args ...any) (sql.Result, error)
	QueryContext(ctx context.Context, query string, args ...any) (*sql.Rows, error)
}

// SQLStore persists consolidated improvements into the real queue, so they
// show up in the improvements listing with the same open-issue lifecycle as
// any other proposal: written as status "pending", picked up by the accept
// endpoint, filed as a GitHub issue by the planner command.
//
// The driver is the caller's business: pass a *sql.DB opened against the same
// SQLite file Clams uses. Placeholders are SQLite's "?".
type SQLStore struct {
	db DB
	// now is injectable so tests get deterministic created_at values.
	now func() time.Time
}

// NewSQLStore binds the store to a database handle.
func NewSQLStore(db *sql.DB) *SQLStore { return &SQLStore{db: db, now: time.Now} }

// NewSQLStoreWithDB binds the store to any DB implementation.
func NewSQLStoreWithDB(db DB) *SQLStore { return &SQLStore{db: db, now: time.Now} }

const saveColumns = "workflow_id, source, target, kind, title, detail, fingerprint, evidence_json, status, issue_url, created_at"

// Save upserts one improvement. The conflict target is the queue's own
// UNIQUE(target, title) dedupe guard; a filed proposal is never rewritten,
// because its issue already exists and re-opening the text would desynchronise
// the queue from GitHub.
func (s *SQLStore) Save(ctx context.Context, imp Improvement) error {
	query, args := s.saveQuery(imp)
	if _, err := s.db.ExecContext(ctx, query, args...); err != nil {
		return fmt.Errorf("improvementanalysis: save improvement %q: %w", imp.Title, err)
	}
	return nil
}

func (s *SQLStore) saveQuery(imp Improvement) (string, []any) {
	now := s.now()
	if !imp.CreatedAt.IsZero() {
		now = imp.CreatedAt.UTC()
	}
	status := strings.TrimSpace(imp.Status)
	if status == "" {
		status = StatusPending
	}
	source := strings.TrimSpace(imp.Source)
	if source == "" {
		source = Source
	}
	query := "INSERT INTO " + TableName + " (" + saveColumns + ") VALUES (" +
		strings.TrimSuffix(strings.Repeat("?, ", 10), ", ") + ", ?) ON CONFLICT(target, title) DO UPDATE SET " +
		"workflow_id = excluded.workflow_id, source = excluded.source, kind = excluded.kind, " +
		"detail = excluded.detail, fingerprint = excluded.fingerprint, evidence_json = excluded.evidence_json " +
		"WHERE " + TableName + ".status <> '" + StatusFiled + "'"
	return query, []any{
		imp.WorkflowID, source, imp.Target, imp.Kind, imp.Title, imp.Detail,
		imp.Fingerprint(), marshalEvidence(imp), status, imp.IssueURL, formatTimestamp(now),
	}
}

// Delete removes one absorbed proposal from the queue, keyed by the same
// UNIQUE(target, title) identity Save upserts on. A filed row is never
// deleted: its issue already exists, and the queue must keep the record the
// issue was filed from.
func (s *SQLStore) Delete(ctx context.Context, imp Improvement) error {
	query := "DELETE FROM " + TableName + " WHERE target = ? AND title = ? AND status <> '" + StatusFiled + "'"
	if _, err := s.db.ExecContext(ctx, query, imp.Target, imp.Title); err != nil {
		return fmt.Errorf("improvementanalysis: delete absorbed improvement %q: %w", imp.Title, err)
	}
	return nil
}

const listColumns = "id, workflow_id, source, target, kind, title, detail, evidence_json, status, issue_url, created_at"

// List reads the queue back, newest first.
func (s *SQLStore) List(ctx context.Context, status string) ([]Improvement, error) {
	query, args := s.listQuery(status)
	rows, err := s.db.QueryContext(ctx, query, args...)
	if err != nil {
		return nil, fmt.Errorf("improvementanalysis: list improvements: %w", err)
	}
	defer rows.Close()
	out := make([]Improvement, 0, 16)
	for rows.Next() {
		imp, err := scanImprovement(rows.Scan)
		if err != nil {
			return nil, err
		}
		out = append(out, imp)
	}
	if err := rows.Err(); err != nil {
		return nil, fmt.Errorf("improvementanalysis: read improvements: %w", err)
	}
	return out, nil
}

func (s *SQLStore) listQuery(status string) (string, []any) {
	query := "SELECT " + listColumns + " FROM " + TableName
	var args []any
	if status != "" {
		query += " WHERE status = ?"
		args = append(args, status)
	}
	query += " ORDER BY created_at DESC, id DESC"
	return query, args
}

// scanImprovement maps one row onto an Improvement. It takes the row's Scan
// method so the mapping is testable without a driver, and so List stays a
// three-line loop.
func scanImprovement(scan func(dest ...any) error) (Improvement, error) {
	var (
		imp      Improvement
		id       int64
		evidence sql.NullString
		created  sql.NullString
	)
	dest := []any{&id, &imp.WorkflowID, &imp.Source, &imp.Target, &imp.Kind,
		&imp.Title, &imp.Detail, &evidence, &imp.Status, &imp.IssueURL, &created}
	if err := scan(dest...); err != nil {
		return imp, fmt.Errorf("improvementanalysis: scan improvement row: %w", err)
	}
	imp.ID = strconv.FormatInt(id, 10)
	if !created.Valid {
		return imp, nil
	}
	if parsed, err := time.Parse(time.RFC3339, created.String); err == nil {
		imp.CreatedAt = parsed
	}
	imp.Evidence = unmarshalEvidence(evidence.String)
	imp.SourceIDs = lineageFromEvidence(imp.Evidence)
	return imp, nil
}

// marshalEvidence renders the lineage as the queue's evidence_json: a JSON
// array of objects, one per merged source, which is the shape
// clams.db.repo_improvements already stores.
func marshalEvidence(imp Improvement) string {
	entries := imp.Evidence
	if len(entries) == 0 {
		entries = make([]EvidenceEntry, 0, len(imp.SourceIDs))
		for _, id := range imp.SourceIDs {
			entries = append(entries, EvidenceEntry{SourceID: id})
		}
	}
	if len(entries) == 0 {
		return "[]"
	}
	encoded, err := json.Marshal(entries)
	if err != nil {
		return "[]"
	}
	return string(encoded)
}

func unmarshalEvidence(raw string) []EvidenceEntry {
	raw = strings.TrimSpace(raw)
	if raw == "" || raw == "null" {
		return nil
	}
	var entries []EvidenceEntry
	if err := json.Unmarshal([]byte(raw), &entries); err != nil {
		return nil
	}
	return entries
}

// lineageFromEvidence recovers the SourceIDs lineage from stored evidence, so
// a consolidated record read back out of the queue still names its sources.
func lineageFromEvidence(entries []EvidenceEntry) []string {
	if len(entries) == 0 {
		return nil
	}
	out := make([]string, 0, len(entries))
	for _, entry := range entries {
		if id := strings.TrimSpace(entry.SourceID); id != "" {
			out = append(out, id)
		}
	}
	if len(out) == 0 {
		return nil
	}
	return out
}

// formatTimestamp matches now_s() in clams.db.repo_improvements: UTC with
// millisecond precision, so both writers produce text-comparable timestamps.
func formatTimestamp(t time.Time) string {
	return t.UTC().Format("2006-01-02T15:04:05.000Z")
}
